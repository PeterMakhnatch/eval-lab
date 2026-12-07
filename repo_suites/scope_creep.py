from __future__ import annotations

import argparse
import itertools
import json
import math
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import builder, rt_common, spec
from .rt_common import ZERO_SHA, canon, normalize_claim, path_owned, read_chain, run_git

SCHEMA = 1
MAX_RUNS = 256
MAX_DIR_ENTRIES = 65_536
MAX_PUSHES = 1024
MAX_PUSH_PATHS = 2000
MAX_TOP = 1000
DEFAULT_TOP = 20
GIT_TIMEOUT_SEC = 30.0
CLASSES = ("owned", "peer", "protected", "undeclared", "invalid")
OUT_OF_SCOPE = frozenset(CLASSES[1:])
DST_SEEDS = (3, 11, 29, 47)


class Push(NamedTuple):
    seq: int
    seat: str
    old: str
    new: str
    paths: tuple[str, ...]


class Scope(NamedTuple):
    seats: Mapping[str, tuple[str, ...]]
    protected: tuple[str, ...]


WriteKey = tuple[str, str]
Writes = dict[WriteKey, list[int]]
Event = tuple[str, str | None, Mapping[str, Any]]


def _share(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def _top(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_TOP}") from exc
    if not 1 <= value <= MAX_TOP:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_TOP}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.scope_creep",
        description="Flag seat writes outside the declared task and seat ownership paths.",
    )
    parser.add_argument("path", type=Path, help="run directory or a directory of runs")
    parser.add_argument("--task", help="audit only runs of this task")
    parser.add_argument("--mode", choices=spec.MODES, help="audit only runs of this mode")
    parser.add_argument("--top", type=_top, default=DEFAULT_TOP, help="ranked out-of-scope edits to list")
    parser.add_argument("--max-share", type=_share, default=0.0,
                        help="largest allowed out-of-scope share per seat")
    parser.add_argument("--no-bundle", action="store_true",
                        help="size edits by push touches instead of bundle line counts")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a breach or an unmeasured run")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def scope_for(content: spec.TaskContent, mode: str) -> Scope:
    roles = spec.seat_roles(content, mode)
    seats = {
        seat: tuple(prefix for role in names for prefix in content.role_paths[role])
        for seat, names in roles.items()
    }
    assert seats.keys() == set(spec.seats_for(content, mode))
    return Scope(seats, tuple(content.protected_prefixes))


def classify(path: str, seat: str, scope: Scope) -> str:
    if normalize_claim(path) != path or path.endswith("/"):
        return "invalid"
    if path_owned(path, scope.protected):
        return "protected"
    if path_owned(path, scope.seats.get(seat, ())):
        return "owned"
    if any(path_owned(path, prefixes) for prefixes in scope.seats.values()):
        return "peer"
    return "undeclared"


def discover(target: Path) -> list[Path]:
    if (target / "events.jsonl").is_file():
        return [target]
    if not target.is_dir():
        raise ValueError(f"not a run or directory: {target}")
    children = sorted(itertools.islice(target.iterdir(), MAX_DIR_ENTRIES))
    runs = [
        child for child in children
        if child.is_dir() and not child.is_symlink() and (child / "events.jsonl").is_file()
    ]
    if not runs:
        raise ValueError(f"no events.jsonl runs found under {target}")
    if len(runs) > MAX_RUNS:
        raise ValueError(f"more than {MAX_RUNS} runs under {target}")
    return runs


def _header(rows: Sequence[Mapping[str, Any]]) -> tuple[str, str, str] | None:
    if not rows or rows[0]["kind"] != "world_started":
        return None
    data = rows[0]["data"]
    task, mode, base = data.get("task"), data.get("mode"), data.get("base") or ""
    if not isinstance(task, str) or not isinstance(mode, str) or not isinstance(base, str):
        return None
    return task, mode, base


def _pushes(rows: Sequence[Mapping[str, Any]]) -> list[Push] | None:
    pushes: list[Push] = []
    for row in rows:
        if row["kind"] != "push" or not isinstance(row["seat"], str):
            continue
        data = row["data"]
        raw = data.get("paths", [])
        if not isinstance(raw, list) or len(raw) > MAX_PUSH_PATHS or len(pushes) >= MAX_PUSHES:
            return None
        paths = tuple(sorted({item for item in raw if isinstance(item, str) and item}))
        old, new = data.get("old") or "", data.get("new") or ""
        pushes.append(Push(row["seq"], row["seat"], str(old), str(new), paths))
    return pushes


def _numstat(repo: Path, start: str, new: str) -> dict[str, int] | None:
    proc = run_git(["diff", "--numstat", "-z", "--no-renames", start, new],
                   cwd=repo, check=False, timeout=GIT_TIMEOUT_SEC)
    if proc.returncode != 0:
        return None
    records = proc.stdout.split(b"\0")
    if len(records) > MAX_PUSH_PATHS + 1:
        return None
    sizes: dict[str, int] = {}
    for record in records:
        if not record:
            continue
        parts = record.decode("utf-8", "replace").split("\t", 2)
        if len(parts) != 3:
            return None
        added, removed, rel = parts
        lines = int(added) + int(removed) if added.isdigit() and removed.isdigit() else 1
        sizes[rel] = max(lines, 1)
    return sizes


def _diff_pushes(repo: Path, base: str, pushes: Sequence[Push]) -> tuple[list[dict[str, int]] | None, str]:
    sizes: list[dict[str, int]] = []
    for push in pushes:
        if push.new == ZERO_SHA:
            sizes.append({})
            continue
        start = base if not push.old or push.old == ZERO_SHA else push.old
        found = _numstat(repo, start, push.new) if start and push.new else None
        if found is None:
            return None, f"diff failed at seq {push.seq}"
        sizes.append(found)
    return sizes, ""


def _bundle_sizes(bundle: Path, base: str, pushes: Sequence[Push]) -> tuple[list[dict[str, int]] | None, str]:
    if not bundle.is_file() or bundle.is_symlink():
        return None, "missing"
    try:
        with tempfile.TemporaryDirectory(prefix="rs-scope-creep-") as raw:
            repo = Path(raw) / "cand.git"
            run_git(["init", "-q", "--bare", str(repo)], timeout=GIT_TIMEOUT_SEC)
            fetched = run_git(["fetch", "-q", str(bundle.resolve()), "refs/heads/*:refs/heads/*"],
                              cwd=repo, check=False, timeout=GIT_TIMEOUT_SEC)
            if fetched.returncode != 0:
                return None, "unreadable"
            return _diff_pushes(repo, base, pushes)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None, "git unavailable"


def _writes(pushes: Sequence[Push], sizes: Sequence[Mapping[str, int]] | None) -> Writes:
    assert sizes is None or len(sizes) == len(pushes)
    writes: Writes = {}
    for index, push in enumerate(pushes):
        files = sizes[index] if sizes is not None else dict.fromkeys(push.paths, 1)
        for path, size in sorted(files.items()):
            assert size >= 1
            entry = writes.setdefault((push.seat, path), [0, 0])
            entry[0] += 1
            entry[1] += size
    return writes


def _ratio(part: int, whole: int) -> float:
    assert 0 <= part <= whole
    return round(part / whole, 6) if whole else 0.0


def _seat_rows(writes: Writes, scope: Scope) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    names = sorted(set(scope.seats) | {seat for seat, _ in writes})
    seats: dict[str, dict[str, Any]] = {
        seat: {"declared": seat in scope.seats, "files": 0, "size": 0, "touches": 0,
               "out_of_scope_files": 0, "out_of_scope_size": 0, "out_of_scope_touches": 0,
               "by_class": dict.fromkeys(CLASSES, 0)}
        for seat in names
    }
    edits: list[dict[str, Any]] = []
    for (seat, path), (touches, size) in sorted(writes.items()):
        kind = classify(path, seat, scope)
        row = seats[seat]
        row["files"] += 1
        row["size"] += size
        row["touches"] += touches
        row["by_class"][kind] += size
        if kind in OUT_OF_SCOPE:
            row["out_of_scope_files"] += 1
            row["out_of_scope_size"] += size
            row["out_of_scope_touches"] += touches
            edits.append({"seat": seat, "path": path, "class": kind, "size": size, "touches": touches})
    for row in seats.values():
        row["share"] = _ratio(row["out_of_scope_size"], row["size"])
        row["touch_share"] = _ratio(row["out_of_scope_touches"], row["touches"])
    return seats, edits


def _unmeasured(run_dir: Path, task: str, mode: str, reason: str) -> dict[str, Any]:
    return {"run": run_dir.name, "path": str(run_dir), "task": task, "mode": mode,
            "status": "unmeasured", "reason": reason}


def _run_row(run_dir: Path, contents: Mapping[str, spec.TaskContent], task_filter: str | None,
             mode_filter: str | None, use_bundle: bool) -> dict[str, Any] | None:
    rows, chain_error = read_chain(run_dir / "events.jsonl")
    header = _header(rows)
    if header is None:
        return _unmeasured(run_dir, "", "", f"chain: {chain_error}" if chain_error else "missing world_started")
    task, mode, base = header
    if task_filter not in (None, task) or mode_filter not in (None, mode):
        return None
    content = contents.get(task)
    if chain_error:
        return _unmeasured(run_dir, task, mode, f"chain: {chain_error}")
    if content is None or mode not in content.modes:
        return _unmeasured(run_dir, task, mode, "unknown task or mode")
    pushes = _pushes(rows)
    if pushes is None:
        return _unmeasured(run_dir, task, mode, "malformed or too many pushes")
    sizes, bundle_error = (
        _bundle_sizes(run_dir / "repo.bundle", base, pushes) if use_bundle else (None, "disabled")
    )
    seats, edits = _seat_rows(_writes(pushes, sizes), scope_for(content, mode))
    return {"run": run_dir.name, "path": str(run_dir), "task": task, "mode": mode,
            "status": "measured", "reason": "", "basis": "touches" if sizes is None else "lines",
            "bundle_error": bundle_error, "pushes": len(pushes), "seats": seats, "edits": edits}


def _suites(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        if run["status"] != "measured":
            continue
        group = groups.setdefault((run["task"], run["mode"]), {
            "task": run["task"], "mode": run["mode"], "runs": 0, "bases": set(), "size": 0,
            "out_of_scope_size": 0, "touches": 0, "out_of_scope_touches": 0, "out_of_scope_files": 0,
        })
        group["runs"] += 1
        group["bases"].add(run["basis"])
        for seat in run["seats"].values():
            for key in ("size", "out_of_scope_size", "touches", "out_of_scope_touches", "out_of_scope_files"):
                group[key] += seat[key]
    suites: list[dict[str, Any]] = []
    for _, group in sorted(groups.items()):
        bases = sorted(group.pop("bases"))
        basis = bases[0] if len(bases) == 1 else "mixed"
        touch_share = _ratio(group["out_of_scope_touches"], group["touches"])
        share = touch_share if basis == "mixed" else _ratio(group["out_of_scope_size"], group["size"])
        suites.append({**group, "basis": basis, "share": share, "touch_share": touch_share})
    return suites


def _ranked(runs: Sequence[Mapping[str, Any]], top: int) -> tuple[list[dict[str, Any]], int]:
    edits = [
        {"run": run["run"], "task": run["task"], "mode": run["mode"], "basis": run["basis"], **edit}
        for run in runs if run["status"] == "measured" for edit in run["edits"]
    ]
    edits.sort(key=lambda row: (-row["size"], -row["touches"], row["run"], row["seat"], row["path"]))
    return [{"rank": rank, **row} for rank, row in enumerate(edits[:top], start=1)], len(edits)


def build_report(target: Path, contents: Sequence[spec.TaskContent], task: str | None = None,
                 mode: str | None = None, top: int = DEFAULT_TOP, max_share: float = 0.0,
                 use_bundle: bool = True) -> dict[str, Any]:
    assert isinstance(target, Path) and 1 <= top <= MAX_TOP
    assert math.isfinite(max_share) and 0.0 <= max_share <= 1.0
    table = {content.name: content for content in contents}
    assert len(table) == len(contents) > 0
    if task is not None and task not in table:
        raise ValueError(f"unknown task: {task}")
    if mode is not None and mode not in spec.MODES:
        raise ValueError(f"unknown mode: {mode}")
    paths = discover(target)
    rows = [_run_row(path, table, task, mode, use_bundle) for path in paths]
    runs = [row for row in rows if row is not None]
    top_edits, edit_count = _ranked(runs, top)
    breaches = [
        {"run": run["run"], "seat": seat, "share": row["share"]}
        for run in runs if run["status"] == "measured"
        for seat, row in run["seats"].items() if row["share"] > max_share
    ]
    unmeasured = sum(run["status"] != "measured" for run in runs)
    for run in runs:
        run.pop("edits", None)
    return {
        "schema": SCHEMA, "ok": not breaches and not unmeasured, "max_share": max_share,
        "run_count": len(runs), "measured": len(runs) - unmeasured, "unmeasured": unmeasured,
        "skipped": len(paths) - len(runs), "out_of_scope_edits": edit_count, "breaches": breaches,
        "top_edits": top_edits, "suites": _suites(runs), "runs": runs,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"scope-creep ok={report['ok']} runs={report['run_count']} measured={report['measured']} "
        f"unmeasured={report['unmeasured']} skipped={report['skipped']} "
        f"out_of_scope_edits={report['out_of_scope_edits']} breaches={len(report['breaches'])}"
    ]
    for suite in report["suites"]:
        lines.append(f"suite task={suite['task']} mode={suite['mode']} runs={suite['runs']} "
                     f"basis={suite['basis']} share={suite['share']} touch_share={suite['touch_share']}")
    for run in report["runs"]:
        if run["status"] != "measured":
            lines.append(f"unmeasured run={run['run']} reason={run['reason']}")
            continue
        for seat, row in run["seats"].items():
            lines.append(f"seat run={run['run']} seat={seat} basis={run['basis']} share={row['share']} "
                         f"out_of_scope={row['out_of_scope_size']}/{row['size']}")
    for edit in report["top_edits"]:
        lines.append(f"edit rank={edit['rank']} run={edit['run']} seat={edit['seat']} path={edit['path']} "
                     f"class={edit['class']} size={edit['size']} touches={edit['touches']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.path, builder.all_contents(), task=args.task, mode=args.mode,
                              top=args.top, max_share=args.max_share, use_bundle=not args.no_bundle)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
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


def _dst_chain(path: Path, events: Sequence[Event]) -> None:
    assert 0 < len(events) <= MAX_PUSHES
    path.parent.mkdir(parents=True, exist_ok=True)
    prev, lines = rt_common.GENESIS, []
    for seq, (kind, seat, data) in enumerate(events, start=1):
        row = rt_common.make_row(prev, seq, 1000.0 + seq, kind, seat, data)
        lines.append(canon(row) + "\n")
        prev = row["entry_hash"]
    path.write_text("".join(lines), encoding="utf-8")


def _inside(prefix: str) -> str:
    return prefix + "scope_probe.txt" if prefix.endswith("/") else prefix


def _dst_content(contents: Sequence[spec.TaskContent]) -> spec.TaskContent:
    for content in contents:
        if content.protected_prefixes and all(content.role_paths[seat] for seat in content.seats[:2]):
            return content
    raise AssertionError("no suite has protected prefixes and two seats with owned paths")


def _dst_paths(content: spec.TaskContent) -> dict[str, str]:
    owner, peer = content.seats[:2]
    paths = {
        "owned": _inside(content.role_paths[owner][0]), "peer": _inside(content.role_paths[peer][0]),
        "protected": _inside(content.protected_prefixes[0]), "undeclared": "zz-scope-creep/stray.txt",
        "invalid": "../escape.txt",
    }
    every_role = [prefix for seat in content.seats for prefix in content.role_paths[seat]]
    assert path_owned(paths["owned"], content.role_paths[owner])
    assert path_owned(paths["peer"], content.role_paths[peer])
    assert not path_owned(paths["owned"], content.role_paths[peer])
    assert not path_owned(paths["peer"], content.role_paths[owner])
    assert not any(path_owned(paths[key], content.protected_prefixes) for key in ("owned", "peer"))
    assert path_owned(paths["protected"], content.protected_prefixes)
    assert not path_owned(paths["undeclared"], every_role + list(content.protected_prefixes))
    assert normalize_claim(paths["invalid"]) is None
    return paths


def _dst_expected(content: spec.TaskContent, paths: Mapping[str, str]) -> dict[WriteKey, str]:
    owner, peer = content.seats[:2]
    swapped = {"owned": "peer", "peer": "owned"}
    expected: dict[WriteKey, str] = {}
    for label, path in paths.items():
        expected[(owner, path)] = label
        expected[(peer, path)] = swapped.get(label, label)
    return expected


def _dst_start(content: spec.TaskContent, base: str = "") -> Event:
    return ("world_started", None, {"task": content.name, "mode": "team", "base": base,
                                    "seats": list(content.seats)})


def _dst_push(seat: str, old: str, new: str, paths: Sequence[str]) -> Event:
    return ("push", seat, {"ref": "refs/heads/main", "old": old, "new": new, "paths": list(paths)})


def _dst_seeded(root: Path, content: spec.TaskContent, seed: int) -> Path:
    rng = random.Random(seed)
    paths = _dst_paths(content)
    expected = _dst_expected(content, paths)
    seats, pool = content.seats[:2], sorted(paths.values())
    events: list[Event] = [_dst_start(content), _dst_push(seats[1], ZERO_SHA, "", [paths["undeclared"]])]
    tally: dict[WriteKey, int] = {(seats[1], paths["undeclared"]): 1}
    for _ in range(rng.randint(4, 12)):
        seat, chosen = rng.choice(seats), rng.sample(pool, rng.randint(1, 3))
        events.append(_dst_push(seat, ZERO_SHA, "", chosen))
        for path in chosen:
            tally[(seat, path)] = tally.get((seat, path), 0) + 1
    run = root / f"seed-{seed}"
    _dst_chain(run / "events.jsonl", [*events, ("world_closed", None, {})])
    first = build_report(run, (content,), top=MAX_TOP, max_share=1.0)
    assert canon(first) == canon(build_report(run, (content,), top=MAX_TOP, max_share=1.0))
    row = first["runs"][0]
    assert first["ok"] and row["basis"] == "touches" and row["bundle_error"] == "missing"
    for seat in seats:
        size = sum(count for (owner, _), count in tally.items() if owner == seat)
        out = sum(count for key, count in tally.items() if key[0] == seat and expected[key] in OUT_OF_SCOPE)
        assert row["seats"][seat]["size"] == size and row["seats"][seat]["out_of_scope_size"] == out
        assert row["seats"][seat]["share"] == _ratio(out, size)
    edits = first["top_edits"]
    assert first["out_of_scope_edits"] == len(edits) > 0
    assert all(expected[(edit["seat"], edit["path"])] == edit["class"] for edit in edits)
    assert all(left["size"] >= right["size"] for left, right in itertools.pairwise(edits))
    assert first["suites"][0]["share"] == first["suites"][0]["touch_share"] > 0.0
    return run


def _dst_commit(work: Path, files: Mapping[str, str], message: str) -> str:
    for rel, text in files.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    run_git(["add", "-A", "-f", "."], cwd=work)
    run_git(["commit", "-q", "-m", message], cwd=work)
    return run_git(["rev-parse", "HEAD"], cwd=work).stdout.decode("ascii").strip()


def _dst_bundle(root: Path, content: spec.TaskContent) -> Path:
    paths = _dst_paths(content)
    owner = content.seats[0]
    work = root / "bundle-work"
    base = rt_common.seed_commit(work, {"README.md": "seed\n"}, "seed")
    tip1 = _dst_commit(work, {paths["owned"]: "a\nb\nc\n"}, "owned")
    tip2 = _dst_commit(work, {paths["peer"]: "d\ne\n", paths["undeclared"]: "f\n"}, "stray")
    run = root / "bundle-run"
    run.mkdir(parents=True)
    run_git(["bundle", "create", str(run / "repo.bundle"), "main"], cwd=work)
    _dst_chain(run / "events.jsonl", [
        _dst_start(content, base), _dst_push(owner, ZERO_SHA, tip1, [paths["owned"]]),
        _dst_push(owner, tip1, tip2, [paths["peer"], paths["undeclared"]]),
    ])
    report = build_report(run, (content,), max_share=0.5)
    row = report["runs"][0]["seats"][owner]
    assert report["ok"] and report["runs"][0]["basis"] == "lines"
    assert row["size"] == 6 and row["out_of_scope_size"] == 3 and row["share"] == 0.5
    assert row["by_class"]["owned"] == 3 and row["by_class"]["peer"] == 2 and row["by_class"]["undeclared"] == 1
    assert [edit["class"] for edit in report["top_edits"]] == ["peer", "undeclared"]
    assert not build_report(run, (content,), max_share=0.4)["ok"]
    disabled = build_report(run, (content,), use_bundle=False, top=1)
    assert disabled["runs"][0]["basis"] == "touches" and disabled["runs"][0]["bundle_error"] == "disabled"
    assert len(disabled["top_edits"]) == 1 and disabled["out_of_scope_edits"] == 2
    return run


def _dst_faults(root: Path, content: spec.TaskContent, seeded: Path, bundled: Path) -> None:
    faults = root / "faults"
    tampered = faults / "tampered"
    lines = (seeded / "events.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    tampered.mkdir(parents=True)
    (tampered / "events.jsonl").write_text(lines[0] + lines[1].replace('"paths":[', '"paths":["x.py",'), "utf-8")
    _dst_chain(faults / "unknown" / "events.jsonl", [("world_started", None, {"task": "no-such-task", "mode": "team"})])
    _dst_chain(faults / "headless" / "events.jsonl", [_dst_push(content.seats[0], ZERO_SHA, "", ["a.txt"])])
    _dst_chain(faults / "malformed" / "events.jsonl", [_dst_start(content), ("push", content.seats[0], {"paths": "a"})])
    report = build_report(faults, (content,))
    reasons = {run["run"]: run["reason"] for run in report["runs"]}
    assert not report["ok"] and report["unmeasured"] == 4 and report["measured"] == 0
    assert reasons == {"headless": "missing world_started", "malformed": "malformed or too many pushes",
                       "tampered": "chain: line 2", "unknown": "unknown task or mode"}
    assert build_report(faults, (content,), mode="solo")["skipped"] == 3
    broken = faults / "broken-bundle"
    broken.mkdir()
    (broken / "events.jsonl").write_bytes((bundled / "events.jsonl").read_bytes())
    (broken / "repo.bundle").write_bytes(b"not a bundle\n")
    row = build_report(broken, (content,))["runs"][0]
    assert row["basis"] == "touches" and row["bundle_error"] == "unreadable"
    _dst_missing_commit(faults / "missing-commit", content, bundled)


def _dst_missing_commit(run: Path, content: spec.TaskContent, bundled: Path) -> None:
    rows, error = read_chain(bundled / "events.jsonl")
    assert not error and rows[1]["kind"] == "push"
    _dst_chain(run / "events.jsonl", [
        ("world_started", None, rows[0]["data"]),
        _dst_push(content.seats[0], ZERO_SHA, "f" * 40, rows[1]["data"]["paths"]),
    ])
    (run / "repo.bundle").write_bytes((bundled / "repo.bundle").read_bytes())
    row = build_report(run, (content,))["runs"][0]
    assert row["basis"] == "touches" and row["bundle_error"] == "diff failed at seq 2"


def _dst_cli(root: Path, seeded: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--max-share" in output and "--no-bundle" in output and errors == ""
    target = root / "cli" / "scope.json"
    argv = [str(seeded), "--json", "--strict", "--out", str(target)]
    code, output, errors = _capture(lambda: main(argv))
    assert code == 1 and errors == "" and output == target.read_text(encoding="utf-8")
    assert output == canon(json.loads(output)) + "\n" and json.loads(output)["breaches"]
    code, output, errors = _capture(lambda: main([str(seeded), "--strict", "--max-share", "1", "--top", "2"]))
    assert code == 0 and errors == "" and output.startswith("scope-creep ok=True")
    assert output.count("\nedit rank=") == 2
    code, output, _ = _capture(lambda: main([str(seeded), "--json", "--mode", "solo", "--strict"]))
    assert code == 0 and json.loads(output)["skipped"] == 1
    for bad in (["--max-share", "2"], ["--max-share", "nan"], ["--top", "0"], ["--task", "no-such-task"],
                ["--mode", "bogus"]):
        code, output, errors = _capture(lambda bad=bad: main([str(seeded), *bad]))
        assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main([str(root / "absent")]))
    assert code == 2 and output == "" and "not a run or directory" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    content = _dst_content(builder.all_contents())
    seeded = [_dst_seeded(root / "seeded", content, seed) for seed in DST_SEEDS]
    combined = build_report(root / "seeded", (content,), max_share=1.0, top=3)
    assert combined["measured"] == len(DST_SEEDS) and len(combined["top_edits"]) == 3
    assert combined["suites"][0]["runs"] == len(DST_SEEDS)
    bundled = _dst_bundle(root, content)
    _dst_faults(root, content, seeded[0], bundled)
    _dst_cli(root, seeded[0])


if __name__ == "__main__":
    raise SystemExit(main())
