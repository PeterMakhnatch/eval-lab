from __future__ import annotations

import argparse
import json
import math
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import GENESIS, canon, make_row, read_chain, run_git, seed_commit

SCHEMA, MAX_RUNS, MAX_COMMITS, MAX_FILES, MAX_HUNKS = 1, 128, 256, 256, 2048
MAX_DIFF_BYTES, MAX_TRACKED_LINES, MAX_SEATS = 1 << 20, 4096, 32
MAX_DIRECTORY_ENTRIES, GIT_TIMEOUT = 10_000, 10.0
_HEX = set("0123456789abcdef")
_CFG = (
    "-c", "color.ui=false", "-c", "core.quotePath=false", "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false", "-c", "diff.algorithm=myers", "-c", "diff.renames=false",
)
_FAULTS = {
    "bundle_fetch_failed", "commit_missing", "commit_limit", "seat_limit", "line_track_limit",
    "diff_file_limit", "diff_byte_limit", "quoted_diff_path", "base_missing",
}
_REWARD_FILES = ("details.json", "reward.json", "verifier/reward.json", "report.json")
_MARKERS = ("events.jsonl", "summary.json", "reward.json")
_KEYS = ("lines_added", "lines_removed", "lines_rewritten", "self_reverted", "introduced")


def _unit_rate(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite rate in [0, 1]") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a finite rate in [0, 1]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.patch_churn",
        description="Measure per-seat patch churn and correlate it with verifier outcome.",
    )
    parser.add_argument("--target", type=Path, help="run directory or a directory of runs")
    parser.add_argument("--task", help="keep runs for this task only")
    parser.add_argument("--seat", help="show only this seat; run totals stay complete")
    parser.add_argument("--max-self-revert", type=_unit_rate, default=1.0)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the report is not ok")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(float(value)):
        return None
    return float(value)


def _oid(value: str) -> bool:
    return len(value) == 40 and set(value) <= _HEX and set(value) != {"0"}


def _object(path: Path) -> tuple[dict[str, Any] | None, str]:
    if path.is_symlink() or not path.is_file():
        return None, "symlink" if path.is_symlink() else ""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None, "invalid"
    return (value, "") if isinstance(value, dict) else (None, "invalid")


def _reward_in(payload: Mapping[str, Any]) -> float | None:
    found = _finite(payload.get("reward"))
    verifier = payload.get("verifier_result")
    rewards = verifier.get("rewards") if found is None and isinstance(verifier, dict) else None
    if found is not None or not isinstance(rewards, dict):
        return found
    found = _finite(rewards.get("reward"))
    if found is not None:
        return found
    for index, item in enumerate(rewards.values()):
        if index >= 8:
            break
        found = _finite(item)
        if found is not None:
            return found
    return None


def _load(run_dir: Path, findings: list[str]) -> tuple[float | None, str, str, str, str, dict[str, Any], list[dict[str, Any]]]:
    summary, summary_error = _object(run_dir / "summary.json")
    if summary_error:
        findings.append("invalid_summary")
    summary = summary or {}
    reward = _reward_in(summary)
    for rel in _REWARD_FILES:
        if reward is not None:
            break
        payload, error = _object(run_dir.joinpath(*rel.split("/")))
        if error == "invalid":
            findings.append("invalid_reward")
        elif payload is not None:
            reward = _reward_in(payload)
    rows, chain_error = read_chain(run_dir / "events.jsonl")
    if chain_error:
        findings.append("events_missing" if chain_error == "missing" else "chain_invalid")
        rows = []
    started = rows[0]["data"] if rows and rows[0].get("kind") == "world_started" and isinstance(rows[0].get("data"), dict) else {}
    if reward is None:
        reward = _finite(started.get("reward"))
    label = summary.get("label") if isinstance(summary.get("label"), str) and summary.get("label") else run_dir.name
    task = summary.get("task") if isinstance(summary.get("task"), str) and summary.get("task") else ""
    mode = summary.get("mode") if isinstance(summary.get("mode"), str) and summary.get("mode") else ""
    task = task or (started.get("task") if isinstance(started.get("task"), str) else "")
    mode = mode or (started.get("mode") if isinstance(started.get("mode"), str) else "")
    base = started.get("base") if isinstance(started.get("base"), str) else ""
    return reward, str(label), str(task), str(mode), str(base), started, rows


def _discover(target: Path) -> list[Path]:
    assert isinstance(target, Path)
    resolved = target.resolve()
    if not resolved.exists():
        raise ValueError(f"missing path: {target}")
    if resolved.is_dir() and not resolved.is_symlink() and any((resolved / name).is_file() and not (resolved / name).is_symlink() for name in _MARKERS):
        return [resolved]
    if not resolved.is_dir():
        raise ValueError(f"not a run or directory: {target}")
    found: list[Path] = []
    for index, child in enumerate(resolved.iterdir()):
        if index >= MAX_DIRECTORY_ENTRIES:
            raise ValueError("target directory entry limit exceeded")
        if child.is_dir() and not child.is_symlink() and any((child / name).is_file() and not (child / name).is_symlink() for name in _MARKERS):
            found.append(child)
        if len(found) > MAX_RUNS:
            raise ValueError("run limit exceeded")
    return sorted(found)


def _bundle_path(run_dir: Path, findings: list[str]) -> Path | None:
    for rel in ("repo.bundle", "artifacts/logs/world/repo.bundle"):
        path = run_dir.joinpath(*rel.split("/"))
        if path.is_symlink():
            findings.append("bundle_symlink")
            return None
        if path.is_file() and path.stat().st_size > 0:
            return path
    findings.append("bundle_missing")
    return None


def _blank(run_dir: Path, label: str, task: str, mode: str, reward: float | None, findings: list[str], base: str) -> dict[str, Any]:
    if reward is None:
        findings.append("reward_unmeasured")
    outcome = "unmeasured" if reward is None else "pass" if reward == 1.0 else "fail"
    return {
        "label": label, "path": str(run_dir), "task": task, "mode": mode, "reward": reward, "outcome": outcome,
        "complete": False, "findings": sorted(set(findings)), "base": base, "tip": base, "final_patch_bytes": 0,
        "final_patch_lines": 0, "gross_churn": 0, "lines_added": 0, "lines_removed": 0, "lines_rewritten": 0,
        "self_reverted": 0, "introduced": 0, "self_revert_rate": 0.0, "seats": {},
    }


def _git(args: Sequence[str], repo: Path) -> Any:
    return run_git([*_CFG, *args], cwd=repo, check=False, timeout=GIT_TIMEOUT)


def _diff_bytes(repo: Path, start: str, tip: str) -> bytes:
    if not _oid(start) or not _oid(tip):
        raise ValueError("commit_missing")
    if start == tip:
        return b""
    proc = _git(["diff", "--unified=0", "--no-renames", "--no-ext-diff", "--no-textconv", start, tip], repo)
    if proc.returncode != 0 or len(proc.stdout) > MAX_DIFF_BYTES:
        raise ValueError("commit_missing" if proc.returncode else "diff_byte_limit")
    return proc.stdout


def _rev_list(repo: Path, start: str, tip: str) -> list[str]:
    proc = _git(["rev-list", "--reverse", "--first-parent", f"{start}..{tip}", f"--max-count={MAX_COMMITS + 1}"], repo)
    if proc.returncode != 0:
        raise ValueError("commit_missing")
    rows = [line.decode("ascii").strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(rows) > MAX_COMMITS or any(not _oid(item) for item in rows):
        raise ValueError("commit_limit" if len(rows) > MAX_COMMITS else "commit_missing")
    return rows


def _parent(repo: Path, commit: str) -> str:
    proc = _git(["rev-parse", "--verify", f"{commit}^"], repo)
    parent = proc.stdout.decode("ascii").strip()
    if proc.returncode != 0 or not _oid(parent):
        raise ValueError("commit_missing")
    return parent


def _parse_patch(patch: bytes) -> list[tuple[str, list[tuple[list[str], list[str]]]]]:
    if len(patch) > MAX_DIFF_BYTES:
        raise ValueError("diff_byte_limit")
    files: list[tuple[str, list[tuple[list[str], list[str]]]]] = []
    path, hunks, minus, plus, binary, in_hunk = "", [], [], [], False, False
    lines = patch.decode("utf-8", "surrogateescape").splitlines()
    assert len(lines) <= MAX_DIFF_BYTES
    for line in lines:
        if line.startswith("diff --git "):
            if minus or plus:
                hunks.append((minus, plus))
            if path and not binary:
                files.append((path, hunks))
            if len(files) > MAX_FILES:
                raise ValueError("diff_file_limit")
            path, hunks, minus, plus, binary, in_hunk = "", [], [], [], False, False
        elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            binary, in_hunk = True, False
        elif not binary and line.startswith("@@"):
            if minus or plus:
                hunks.append((minus, plus))
            minus, plus, in_hunk = [], [], True
            if len(hunks) >= MAX_HUNKS:
                raise ValueError("diff_byte_limit")
        elif not binary and not in_hunk and line.startswith(("+++ b/", "--- a/")):
            prefix = "+++ b/" if line.startswith("+++ ") else "--- a/"
            raw = line[len(prefix):]
            if (prefix == "+++ b/" or not path) and raw and not raw.startswith('"') and "\\" not in raw:
                path = raw
            elif raw.startswith('"') or "\\" in raw:
                raise ValueError("quoted_diff_path")
        elif in_hunk and not binary and line[:1] in "+-":
            (plus if line.startswith("+") else minus).append(line[1:])
    if minus or plus:
        hunks.append((minus, plus))
    if path and not binary:
        files.append((path, hunks))
    if len(files) > MAX_FILES:
        raise ValueError("diff_file_limit")
    return files


def _rate(reverted: int, introduced: int) -> float:
    assert 0 <= reverted <= introduced
    return 0.0 if introduced == 0 else round(reverted / introduced, 6)


def _apply_patch(seat: dict[str, Any], files: Sequence[tuple[str, list[tuple[list[str], list[str]]]]]) -> None:
    assert len(files) <= MAX_FILES
    for path, hunks in files:
        assert len(hunks) <= MAX_HUNKS
        for minus, plus in hunks:
            overlap = min(len(minus), len(plus))
            seat["lines_rewritten"] += overlap
            seat["lines_added"] += len(plus) - overlap
            seat["lines_removed"] += len(minus) - overlap
            counts = seat["_seen"].get(path)
            for text in minus:
                if counts and counts.get(text, 0) > 0:
                    counts[text] -= 1
                    seat["self_reverted"] += 1
            for text in plus:
                if seat["_tracked"] >= MAX_TRACKED_LINES:
                    raise ValueError("line_track_limit")
                bucket = seat["_seen"].setdefault(path, {})
                bucket[text] = bucket.get(text, 0) + 1
                seat["_tracked"] += 1


def _pushes(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for row in rows:
        data = row.get("data")
        if row.get("kind") != "push" or not isinstance(data, dict):
            continue
        seat, old, new = row.get("seat"), data.get("old"), data.get("new")
        if not isinstance(seat, str) or not seat or not isinstance(old, str) or not isinstance(new, str):
            raise ValueError("commit_missing")
        found.append({"seat": seat, "old": old, "new": new})
        if len(found) > MAX_COMMITS:
            raise ValueError("commit_limit")
    return found


def _assign(repo: Path, pushes: Sequence[Mapping[str, str]], base: str) -> dict[str, list[str]]:
    assigned: dict[str, list[str]] = {}
    seen: set[str] = set()
    for push in pushes:
        start = base if not _oid(push["old"]) else push["old"]
        if not _oid(start) or not _oid(push["new"]):
            raise ValueError("commit_missing")
        bucket = assigned.setdefault(push["seat"], [])
        for commit in _rev_list(repo, start, push["new"]):
            if commit not in seen:
                seen.add(commit)
                bucket.append(commit)
            if len(seen) > MAX_COMMITS:
                raise ValueError("commit_limit")
        if len(assigned) > MAX_SEATS:
            raise ValueError("seat_limit")
    return assigned


def _patch_size(repo: Path, commits: Sequence[str]) -> tuple[int, str]:
    assert len(commits) <= MAX_COMMITS
    if not commits:
        return 0, "empty"
    parent = _parent(repo, commits[0])
    if _rev_list(repo, parent, commits[-1]) == list(commits):
        return len(_diff_bytes(repo, parent, commits[-1])), "net"
    total = sum(len(_diff_bytes(repo, _parent(repo, commit), commit)) for commit in commits)
    assert 0 <= total <= MAX_DIFF_BYTES * MAX_COMMITS
    return total, "gross"


def _measure_seats(repo: Path, assigned: Mapping[str, list[str]], names: Sequence[str]) -> dict[str, dict[str, Any]]:
    public: dict[str, dict[str, Any]] = {}
    assert len(names) <= MAX_SEATS
    for name in names:
        seat: dict[str, Any] = {
            "commits": 0, "lines_added": 0, "lines_removed": 0, "lines_rewritten": 0, "self_reverted": 0,
            "final_patch_bytes": 0, "final_patch_kind": "empty", "_seen": {}, "_tracked": 0,
        }
        commits = assigned.get(name, [])
        assert len(commits) <= MAX_COMMITS
        for commit in commits:
            seat["commits"] += 1
            _apply_patch(seat, _parse_patch(_diff_bytes(repo, _parent(repo, commit), commit)))
        seat["final_patch_bytes"], seat["final_patch_kind"] = _patch_size(repo, commits)
        introduced = seat["lines_added"] + seat["lines_rewritten"]
        public[name] = {
            "commits": seat["commits"], "lines_added": seat["lines_added"], "lines_removed": seat["lines_removed"],
            "lines_rewritten": seat["lines_rewritten"], "self_reverted": seat["self_reverted"], "introduced": introduced,
            "self_revert_rate": _rate(seat["self_reverted"], introduced),
            "final_patch_bytes": seat["final_patch_bytes"], "final_patch_kind": seat["final_patch_kind"],
        }
    return public


def _open_bundle(bundle: Path, scratch: Path) -> Path:
    repo = scratch / "repo.git"
    if _git(["init", "-q", "--bare", str(repo)], scratch).returncode != 0:
        raise ValueError("bundle_fetch_failed")
    if _git(["fetch", "-q", str(bundle), "refs/heads/*:refs/heads/*"], repo).returncode != 0:
        raise ValueError("bundle_fetch_failed")
    return repo


def _measure_git(
    scratch: Path, bundle: Path, rows: Sequence[Mapping[str, Any]], started: Mapping[str, Any],
    label: str, task: str, mode: str, run_path: str, base: str,
) -> dict[str, Any]:
    if not _oid(base):
        raise ValueError("base_missing")
    repo, pushes = _open_bundle(bundle, scratch), _pushes(rows)
    assigned = _assign(repo, pushes, base)
    raw = started.get("seats")
    names = [item for item in raw if isinstance(item, str) and item] if isinstance(raw, list) else []
    names.extend(seat for seat in assigned if seat not in names)
    if len(names) > MAX_SEATS:
        raise ValueError("seat_limit")
    seats = _measure_seats(repo, assigned, names)
    totals = {key: sum(int(stats[key]) for stats in seats.values()) for key in _KEYS}
    tip = next((push["new"] for push in reversed(pushes) if _oid(push["new"])), base)
    final = _diff_bytes(repo, base, tip)
    added = removed = rewritten = 0
    for _path, hunks in _parse_patch(final):
        for minus, plus in hunks:
            overlap = min(len(minus), len(plus))
            rewritten, added, removed = rewritten + overlap, added + len(plus) - overlap, removed + len(minus) - overlap
    return {
        "label": label, "path": run_path, "task": task, "mode": mode, "reward": None, "outcome": "unmeasured",
        "complete": True, "findings": [], "base": base, "tip": tip, "final_patch_bytes": len(final),
        "final_patch_lines": added + removed + rewritten,
        "gross_churn": totals["lines_added"] + totals["lines_removed"] + totals["lines_rewritten"],
        "lines_added": totals["lines_added"], "lines_removed": totals["lines_removed"],
        "lines_rewritten": totals["lines_rewritten"], "self_reverted": totals["self_reverted"],
        "introduced": totals["introduced"], "self_revert_rate": _rate(totals["self_reverted"], totals["introduced"]),
        "seats": seats,
    }


def _measure_run(run_dir: Path) -> dict[str, Any]:
    findings: list[str] = []
    reward, label, task, mode, base, started, rows = _load(run_dir, findings)
    bundle = _bundle_path(run_dir, findings)
    if findings or bundle is None:
        return _blank(run_dir, label, task, mode, reward, findings, base)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-patch-churn-") as raw:
            run = _measure_git(Path(raw), bundle, rows, started, label, task, mode, str(run_dir), base)
    except (OSError, RuntimeError, ValueError) as exc:
        findings.append(str(exc) if str(exc) in _FAULTS else "git_failed")
        return _blank(run_dir, label, task, mode, reward, findings, base)
    if reward is None:
        findings.append("reward_unmeasured")
    outcome = "unmeasured" if reward is None else "pass" if reward == 1.0 else "fail"
    run["reward"], run["outcome"], run["findings"], run["complete"] = reward, outcome, sorted(set(findings)), not findings
    return run


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    assert len(xs) == len(ys) <= MAX_RUNS
    if len(xs) < 2:
        return None
    mean_x, mean_y = math.fsum(xs) / len(xs), math.fsum(ys) / len(ys)
    num = math.fsum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    den_x, den_y = math.fsum((item - mean_x) ** 2 for item in xs), math.fsum((item - mean_y) ** 2 for item in ys)
    if den_x == 0.0 or den_y == 0.0:
        return None
    value = num / math.sqrt(den_x * den_y)
    return None if not math.isfinite(value) else round(max(-1.0, min(1.0, value)), 6)


def _correlate(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    measured = [run for run in runs if run["complete"]]
    assert len(measured) <= MAX_RUNS
    passed = [run for run in measured if run["outcome"] == "pass"]
    failed = [run for run in measured if run["outcome"] == "fail"]
    def mean(values: Sequence[float]) -> float | None:
        return None if not values else round(math.fsum(values) / len(values), 6)
    churn = [float(run["gross_churn"]) for run in measured]
    revert = [float(run["self_revert_rate"]) for run in measured]
    reward = [float(run["reward"]) for run in measured]
    return {
        "metric": "gross_churn", "outcome": "reward", "n": len(measured), "pearson": _pearson(churn, reward),
        "revert_pearson": _pearson(revert, reward), "pass_count": len(passed), "fail_count": len(failed),
        "pass_mean_churn": mean([float(run["gross_churn"]) for run in passed]),
        "fail_mean_churn": mean([float(run["gross_churn"]) for run in failed]),
        "pass_mean_revert": mean([float(run["self_revert_rate"]) for run in passed]),
        "fail_mean_revert": mean([float(run["self_revert_rate"]) for run in failed]),
    }


def build_report(target: Path, task: str | None = None, seat: str | None = None, max_self_revert: float = 1.0) -> dict[str, Any]:
    assert isinstance(target, Path) and 0.0 <= max_self_revert <= 1.0
    paths = _discover(target)
    if not paths:
        raise ValueError(f"no runs found under {target}")
    runs = [_measure_run(path) for path in paths]
    if task is not None:
        runs = [run for run in runs if run["task"] == task]
        if not runs:
            raise ValueError(f"unknown task: {task}")
    assert len(runs) <= MAX_RUNS
    for run in runs:
        if any(stats["self_revert_rate"] > max_self_revert for stats in run["seats"].values()):
            run["findings"] = sorted({*run["findings"], "self_revert_exceeded"})
        if seat is not None:
            run["seats"] = {name: stats for name, stats in run["seats"].items() if name == seat}
    ok = all(run["complete"] and "self_revert_exceeded" not in run["findings"] for run in runs)
    return {
        "schema": SCHEMA, "target": str(target), "run_count": len(runs), "ok": ok,
        "measured_count": sum(bool(run["complete"]) for run in runs), "max_self_revert": max_self_revert,
        "task_filter": task or "", "seat_filter": seat or "", "correlation": _correlate(runs), "runs": runs,
    }


def format_text(report: Mapping[str, Any]) -> str:
    corr = report["correlation"]
    lines = [
        f"schema={report['schema']} runs={report['run_count']} measured={report['measured_count']} "
        f"ok={str(report['ok']).lower()} pearson={corr['pearson']} revert_pearson={corr['revert_pearson']}"
    ]
    assert len(report["runs"]) <= MAX_RUNS
    for run in report["runs"]:
        lines.append(
            f"run={run['label']} task={run['task']} mode={run['mode']} reward={run['reward']} outcome={run['outcome']} "
            f"added={run['lines_added']} removed={run['lines_removed']} rewritten={run['lines_rewritten']} "
            f"churn={run['gross_churn']} revert={run['self_revert_rate']} final_bytes={run['final_patch_bytes']} "
            f"final_lines={run['final_patch_lines']} findings={','.join(run['findings']) or 'none'}"
        )
        assert len(run["seats"]) <= MAX_SEATS
        for name, stats in run["seats"].items():
            lines.append(
                f"  seat={name} added={stats['lines_added']} removed={stats['lines_removed']} "
                f"rewritten={stats['lines_rewritten']} revert={stats['self_revert_rate']} "
                f"final_bytes={stats['final_patch_bytes']} kind={stats['final_patch_kind']}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.target is None:
        parser.error("--target is required")
    try:
        report = build_report(args.target, args.task, args.seat, args.max_self_revert)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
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


def _commit_files(repo: Path, files: Mapping[str, str], message: str) -> str:
    assert files and message
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    run_git(["add", "-A", "-f", "."], cwd=repo)
    run_git(["commit", "-q", "-m", message], cwd=repo)
    sha = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode("ascii").strip()
    assert len(sha) == 40
    return sha


def _plant(
    run_dir: Path, task: str, mode: str, base: str, seats: Sequence[str],
    pushes: Sequence[tuple[str, str, str]], reward: float | None, bundle: Path | None,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    row = make_row(GENESIS, 1, 1.0, "world_started", None, {"task": task, "mode": mode, "base": base, "seats": list(seats)})
    lines, prev = [canon(row)], row["entry_hash"]
    for index, (seat, old, new) in enumerate(pushes, start=2):
        assert index <= MAX_COMMITS
        row = make_row(prev, index, float(index), "push", seat, {"ref": "refs/heads/main", "old": old, "new": new, "paths": []})
        lines.append(canon(row))
        prev = row["entry_hash"]
    (run_dir / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    payload: dict[str, Any] = {"task": task, "mode": mode, "label": run_dir.name}
    if reward is not None:
        payload["reward"] = reward
    (run_dir / "summary.json").write_text(canon(payload), encoding="utf-8")
    if bundle is not None:
        (run_dir / "repo.bundle").write_bytes(bundle.read_bytes())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_body(root)
    args = build_parser().parse_args(())
    assert args.target is None and args.out is None and args.max_self_revert == 1.0 and not args.strict and not args.json


def _dst_body(root: Path) -> None:
    repo, bundle = root / "src", root / "repo.bundle"
    base = seed_commit(repo, {"alpha.py": "keep\n", "beta.py": "keep\ngone\ntail\n", "same.py": "same\n"}, "seed")
    first = _commit_files(repo, {"alpha.py": "keep\nNEW\nextra\n"}, "add")
    mid = _commit_files(repo, {"beta.py": "keep\ntail\nadded\n", "same.py": "SAME\n"}, "beta")
    last = _commit_files(repo, {"alpha.py": "keep\nextra\n"}, "revert")
    run_git(["bundle", "create", str(bundle.resolve()), "--all"], cwd=repo)
    _plant(root / "corr" / "pass", "pass", "team", base, ("alpha",), (("alpha", base, first),), 1.0, bundle)
    _plant(root / "corr" / "fail", "fail", "team", base, ("alpha", "beta", "idle"), (
        ("alpha", base, first), ("beta", first, mid), ("alpha", mid, last),
    ), 0.0, bundle)
    report = build_report(root / "corr")
    by_label = {run["label"]: run for run in report["runs"]}
    fail, passed = by_label["fail"], by_label["pass"]
    assert (fail["seats"]["alpha"]["lines_added"], fail["seats"]["alpha"]["lines_removed"], fail["seats"]["alpha"]["self_revert_rate"]) == (2, 1, 0.5)
    assert fail["seats"]["alpha"]["final_patch_kind"] == "gross" and fail["seats"]["beta"]["lines_rewritten"] == 1
    assert fail["seats"]["beta"]["lines_added"] == fail["seats"]["beta"]["lines_removed"] == 1 and fail["seats"]["beta"]["final_patch_kind"] == "net"
    assert fail["seats"]["idle"]["final_patch_kind"] == "empty" and fail["gross_churn"] == 6 and fail["self_revert_rate"] == 0.25
    assert fail["final_patch_lines"] == 4 and fail["outcome"] == "fail" and passed["gross_churn"] == 2 and passed["outcome"] == "pass"
    assert report["ok"] and report["correlation"]["pearson"] == -1.0 and report["correlation"]["pass_mean_churn"] == 2.0
    faults = root / "faults"
    _plant(faults / "bad-chain", "fault", "team", base, ("alpha",), (), 1.0, None)
    (faults / "bad-chain" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    _plant(faults / "broken-bundle", "fault", "team", base, ("alpha",), (("alpha", base, first),), 0.0, None)
    (faults / "broken-bundle" / "repo.bundle").write_bytes(b"not-a-bundle\n")
    _plant(faults / "no-reward", "fault", "team", base, ("alpha",), (), None, None)
    _plant(faults / "symlink-bundle", "fault", "team", base, ("alpha",), (), 1.0, None)
    (faults / "symlink-bundle" / "repo.bundle").symlink_to(bundle)
    fault_report = build_report(faults)
    found = {run["label"]: run for run in fault_report["runs"]}
    assert found["bad-chain"]["findings"] == ["bundle_missing", "chain_invalid"]
    assert found["broken-bundle"]["findings"] == ["bundle_fetch_failed"] and found["symlink-bundle"]["findings"] == ["bundle_symlink"]
    assert "reward_unmeasured" in found["no-reward"]["findings"] and not fault_report["ok"]
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--task", "--seat"))
    code, output, errors = _capture(lambda: main(("--target", str(faults / "bad-chain"), "--json", "--strict", "--max-self-revert", "0", "--out", str(root / "out.json"))))
    assert code == 1 and output == "" and json.loads((root / "out.json").read_text(encoding="utf-8"))["ok"] is False
    assert _capture(lambda: main(("--target", str(faults / "bad-chain"))))[0] == 0
    for argv in ((), ("--target", str(root / "missing")), ("--target", str(faults), "--max-self-revert", "nan")):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors


if __name__ == "__main__":
    raise SystemExit(main())
