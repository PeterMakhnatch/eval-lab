from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import rt_common, store
from .rt_common import canon

MAX_DIRECTORY_ENTRIES = 100_000
MAX_METADATA_BYTES = 4 << 20
_MARKERS = ("summary.json", "report.json", "events.wal", "events.jsonl")
_FINDING_NAMES = ("unindexed_on_disk", "missing_on_disk", "reward_mismatch", "label_collision")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites store verify-index")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--runs-dir", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=5000, help="maximum DB rows or discovered runs; fail if exceeded")
    parser.add_argument("--unindexed-grades", action="store_true",
                        help="check saved native grades without rerunning tests or updating the DB; --out requires a new file")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _read_object(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    with path.open("rb") as stream:
        data = stream.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ValueError(f"metadata size limit exceeded: {path}")
    try:
        value = json.loads(data)
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _is_run(directory: Path) -> bool:
    if any((directory / name).is_file() and not (directory / name).is_symlink() for name in _MARKERS):
        return True
    result = directory / "result.json"
    trajectory = directory / "agent" / "trajectory.json"
    return result.is_file() and not result.is_symlink() and trajectory.is_file()


def _discover_runs(root: Path, limit: int) -> set[Path]:
    pending = [root]
    found: set[Path] = set()
    scanned = 0
    while pending:
        directory = pending.pop()
        if _is_run(directory):
            found.add(directory)
            if len(found) > limit:
                raise ValueError(f"discovered runs exceed limit {limit}")
        for child in directory.iterdir():
            scanned += 1
            if scanned > MAX_DIRECTORY_ENTRIES:
                raise ValueError(f"directory scan exceeds {MAX_DIRECTORY_ENTRIES} entries")
            if not child.is_symlink() and child.is_dir():
                pending.append(child)
    return found


def _load_rows(db_path: Path, limit: int, *, identities: bool = False) -> list[dict[str, Any]]:
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row
        columns = "run_key,label,task,mode,reward,path" + (",run_id,wal_head" if identities else "")
        rows = conn.execute(
            f"SELECT {columns} FROM runs ORDER BY run_key LIMIT ?",
            (limit + 1,),
        ).fetchall()
    if len(rows) > limit:
        raise ValueError(f"database rows exceed limit {limit}")
    result = []
    for row in rows:
        entry = dict(row)
        raw = entry["path"]
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"invalid runs.path for {entry['run_key']}")
        path = Path(raw)
        if not path.is_absolute():
            path = db_path.parent / path
        entry["path"] = str(path.resolve())
        result.append(entry)
    return result


def _numeric_reward(value: Any) -> bool:
    return isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))


def _result_reward(result: Mapping[str, Any]) -> dict[str, Any]:
    if "reward" in result:
        return {"result.json": result["reward"]}
    verifier = result.get("verifier_result")
    if isinstance(verifier, dict) and isinstance(rewards := verifier.get("rewards"), dict):
        if _numeric_reward(rewards.get("reward")):
            return {"result.json": rewards["reward"]}
        for value in rewards.values():
            if _numeric_reward(value):
                return {"result.json": value}
    return {}


def _disk_metadata(directory: Path) -> tuple[str, dict[str, Any]]:
    summary = _read_object(directory / "summary.json")
    result = _read_object(directory / "result.json")
    label = summary.get("label") or result.get("trial_name") or result.get("label")
    if not label:
        label = _read_object(directory / "report.json").get("label") or directory.name
    rewards = _result_reward(result)
    if "reward" in summary:
        rewards["summary.json"] = summary["reward"]
    for source, value in rewards.items():
        if value is not None and not _numeric_reward(value):
            raise ValueError(f"invalid reward in {directory / source}")
    return str(label), rewards


def _cross_check(
    rows: Sequence[dict[str, Any]], discovered: set[Path]
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    indexed = {Path(row["path"]) for row in rows}
    db_labels = {row["label"] for row in rows if isinstance(row["label"], str) and row["label"]}
    labels: dict[str, set[Path]] = defaultdict(set)
    metadata: dict[Path, tuple[str, dict[str, Any]]] = {}
    for directory in sorted(discovered | indexed):
        if not directory.is_dir():
            continue
        label, rewards = _disk_metadata(directory)
        metadata[directory] = (label, rewards)
        labels[label].add(directory)
        if directory not in indexed:
            findings.append({"code": "unindexed_on_disk", "path": str(directory), "label": label})
    for row in rows:
        directory = Path(row["path"])
        if directory not in metadata:
            findings.append({"code": "missing_on_disk", **row})
            continue
        if row["label"] in db_labels:
            labels[row["label"]].add(directory)
        _, rewards = metadata[directory]
        if any(value != row["reward"] for value in rewards.values()):
            findings.append({"code": "reward_mismatch", **row, "disk_rewards": rewards})
    for label in sorted(labels):
        paths = labels[label]
        if label in db_labels and len(paths) > 1:
            findings.append({"code": "label_collision", "label": label, "paths": sorted(map(str, paths))})
    return findings


def verify_index(db_path: Path, runs_dir: Path, limit: int = 5000, *, unindexed_grades: bool = False) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(runs_dir, Path)
    if type(limit) is not int or not 0 < limit <= MAX_DIRECTORY_ENTRIES:
        raise ValueError(f"limit must be between 1 and {MAX_DIRECTORY_ENTRIES}")
    db_path, runs_dir = db_path.resolve(), runs_dir.resolve()
    if not db_path.is_file():
        raise ValueError(f"database not found: {db_path}")
    if not runs_dir.is_dir():
        raise ValueError(f"runs directory not found: {runs_dir}")
    rows = _load_rows(db_path, limit, identities=unindexed_grades)
    discovered = _discover_runs(runs_dir, limit)
    indexed = rows
    if unindexed_grades:
        indexed = [{k: v for k, v in r.items() if k not in ("run_id", "wal_head")} for r in rows]
    findings = _cross_check(indexed, discovered)
    counts = dict.fromkeys(_FINDING_NAMES, 0)
    for finding in findings:
        counts[finding["code"]] += 1
    assert sum(counts.values()) == len(findings)
    report: dict[str, Any] = {
        "db": str(db_path), "runs_dir": str(runs_dir), "run_count": len(rows),
        "disk_count": len(discovered), **counts, "findings_total": len(findings),
        "healthy": not findings, "findings": findings,
    }
    if unindexed_grades:
        from . import _index_grades
        report["unindexed_grades"] = _index_grades.classify(rows, findings)
    return report


def _format_human(report: Mapping[str, Any]) -> str:
    lines = [
        f"Database: {report['db']}", f"Runs directory: {report['runs_dir']}",
        f"Indexed runs: {report['run_count']}; discovered runs: {report['disk_count']}",
        f"Findings: {report['findings_total']}",
    ]
    lines.extend(f"{name}: {report[name]}" for name in _FINDING_NAMES)
    if grades := report.get("unindexed_grades"):
        lines.append("Unindexed native grades (saved evidence only, no regrading)")
        lines.extend(f"{key}: {value}" for key, value in grades.items())
    lines.extend(canon(finding) for finding in report["findings"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = verify_index(args.db, args.runs_dir, args.limit, unindexed_grades=args.unindexed_grades)
        text = canon(report) if args.json else _format_human(report)
        if args.out is None:
            print(text)
        else:
            if args.out.resolve() == args.db.resolve() or (
                args.out.exists() and args.out.samefile(args.db)
            ):
                raise ValueError("output cannot overwrite the index database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            if args.unindexed_grades:
                with args.out.open("x", encoding="utf-8") as stream:
                    stream.write(text + "\n")
            else:
                args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 1 if args.strict and report["findings_total"] else 0


def _dst_seed(db: Path, runs: Path, seed: int) -> list[Path]:
    rng = random.Random(seed)
    paths = [runs / name for name in ("native", "missing", "harbor")]
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for directory in paths:
            directory.mkdir(parents=True)
            label = directory.name
            reward = rng.choice((0.0, 0.25, 1.0))
            if label == "harbor":
                (directory / "agent").mkdir()
                (directory / "agent" / "trajectory.json").write_text("{}", encoding="utf-8")
                data = {"trial_name": label, "verifier_result": {"rewards": {"reward": reward}}}
                name = "result.json"
            else:
                name = "summary.json"
                data = {"label": label, "reward": reward}
            (directory / name).write_text(canon(data), encoding="utf-8")
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,path) VALUES (?,?,?,?,?,?)",
                (f"key-{label}", label, "task", "solo", reward, str(directory.relative_to(db.parent))),
            )
    return paths


def _dst_faults(db: Path, runs: Path, paths: Sequence[Path]) -> None:
    native, missing, harbor = paths
    (missing / "summary.json").unlink()
    missing.rmdir()
    original = _read_object(native / "summary.json")
    original["reward"] = 1.0 if original["reward"] == 0.0 else 0.0
    (native / "summary.json").write_text(canon(original), encoding="utf-8")
    duplicate = runs / "nested" / "duplicate"
    duplicate.mkdir(parents=True)
    (duplicate / "report.json").write_text(canon({"label": "native"}), encoding="utf-8")
    wal_only = runs / "wal-only"
    wal_only.mkdir()
    (wal_only / "events.wal").touch()
    result = _read_object(harbor / "result.json")
    reward = result["verifier_result"]["rewards"]["reward"]
    result["verifier_result"]["rewards"]["reward"] = 1.0 if reward == 0.0 else 0.0
    (harbor / "result.json").write_text(canon(result), encoding="utf-8")
    report = verify_index(db, runs)
    assert report["unindexed_on_disk"] == 2 and report["missing_on_disk"] == 1
    assert report["reward_mismatch"] == 2 and report["label_collision"] == 1
    assert report["findings_total"] == 6 and not report["healthy"]
    assert report["run_count"] == 3 and report["disk_count"] == 4
    collision, = (item for item in report["findings"] if item["code"] == "label_collision")
    assert collision["paths"] == sorted((str(native.resolve()), str(duplicate.resolve())))
    assert canon(report) == canon(verify_index(db, runs))


def _dst_cli_error(args: list[str], expected: int) -> str:
    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
        try:
            main(args)
        except SystemExit as exc:
            assert exc.code == expected
        else:
            raise AssertionError(f"expected CLI exit {expected}")
    return output.getvalue() + errors.getvalue()


def _dst_cli(db: Path, runs: Path, root: Path) -> None:
    args = ["--db", str(db), "--runs-dir", str(runs)]
    report = verify_index(db, runs)
    with redirect_stdout(StringIO()) as output:
        assert main([*args, "--json", "--strict"]) == 1
    assert output.getvalue() == canon(report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(args) == 0
    assert "Findings: 6" in output.getvalue()
    out = root / "output" / "index.json"
    with redirect_stdout(StringIO()) as output:
        assert main([*args, "--json", "--out", str(out)]) == 0
    assert not output.getvalue() and out.read_text(encoding="utf-8") == canon(report) + "\n"
    assert "--runs-dir" in _dst_cli_error(["--help"], 0)
    assert "--db" in _dst_cli_error(["--runs-dir", str(runs)], 2)
    assert "--runs-dir" in _dst_cli_error(["--db", str(db)], 2)
    assert "database not found" in _dst_cli_error(["--db", str(root / "absent.db"), "--runs-dir", str(runs)], 2)
    assert "runs directory not found" in _dst_cli_error(["--db", str(db), "--runs-dir", str(root / "absent")], 2)
    assert "database rows exceed limit" in _dst_cli_error([*args, "--limit", "2"], 2)
    assert "discovered runs exceed limit" in _dst_cli_error([*args, "--limit", "3"], 2)
    assert "limit must be" in _dst_cli_error([*args, "--limit", "0"], 2)
    assert "cannot overwrite" in _dst_cli_error([*args, "--out", str(db)], 2)


def _dst_saved(folder: Path, tip: str, bundle: bytes, seed: int, passed: bool) -> None:
    folder.mkdir(parents=True)
    start = {"task": "example", "mode": "team", "base": tip}
    opened = rt_common.make_row(rt_common.GENESIS, 1, seed, "world_started", None, start)
    closed = rt_common.make_row(opened["entry_hash"], 2, seed + 1, "world_closed", None, {"refs": {"refs/heads/main": tip}})
    (folder / "events.jsonl").write_text(canon(opened) + "\n" + canon(closed) + "\n", encoding="utf-8")
    (folder / "repo.bundle").write_bytes(bundle)
    details = dict(task="example", mode="team", reward=int(passed), closed=True, checks={"behavior": passed},
                   gates=[], failures=[] if passed else ["check_failed:behavior"], error=None, chain_ok=True)
    summary = dict(details, label=folder.name, run_id=f"run-{seed}", orchestration_mode="team-falsify",
                   seats={"falsifier": {"timed_out": True}}, verifier_error=False)
    (folder / "summary.json").write_text(canon(summary), encoding="utf-8")
    (folder / "details.json").write_text(canon(details), encoding="utf-8")
    (folder / "reward.json").write_text(canon({"reward": int(passed)}), encoding="utf-8")


def _dst_corrupt(db: Path, runs: Path, target: Path, seed: int) -> None:
    rng = random.Random(seed)
    summary, events = target / "summary.json", target / "events.jsonl"
    base = _read_object(summary)
    details = _read_object(target / "details.json")
    faults = [
        (summary, canon(dict(base, reward=True)).encode()),
        (summary, canon(dict(base, run_id="run-" + str(seed + 1))).encode()),
        (summary, canon(dict(base, label="another")).encode()),
        (summary, canon(dict(base, verifier_error=True)).encode()),
        (summary, canon(dict(base, verifier_sha256="bad")).encode()),
        (summary, canon(dict(base, task="other")).encode()),
        (events, events.read_bytes().splitlines(keepends=True)[0]),
        (events, events.read_bytes().replace(b"example", b"other")),
        (target / "reward.json", b'{"reward": 1,"reward": 1}'),
        (target / "details.json", canon(dict(details, checks={"behavior": False})).encode()),
        (target / "repo.bundle", (target / "repo.bundle").read_bytes()[:-1]),
    ]
    rng.shuffle(faults)
    for file, broken in faults:
        before = file.read_bytes()
        file.write_bytes(broken)
        try:
            counts = verify_index(db, runs, unindexed_grades=True)["unindexed_grades"]
            assert counts["saved_pass"] == 0 and counts["unverified"] >= 1
        finally:
            file.write_bytes(before)
    saved = target / "reward.json"
    saved.rename(target / "absent")
    saved.symlink_to(target / "absent")
    assert verify_index(db, runs, unindexed_grades=True)["unindexed_grades"]["saved_pass"] == 0
    saved.unlink()
    assert verify_index(db, runs, unindexed_grades=True)["unindexed_grades"]["saved_pass"] == 0
    (target / "absent").rename(saved)


def _dst_grades(db: Path, root: Path, seed: int) -> None:
    runs = root / "grade-cases"
    tip = rt_common.seed_commit(root / "seed", {"a": "alpha"}, "seed")
    destination = (root / "sample.bundle").resolve()
    rt_common.run_git(["bundle", "create", str(destination), "refs/heads/main", "HEAD"], cwd=root / "seed")
    bundle = destination.read_bytes()
    first, second = runs / "foo", runs / "bar"
    _dst_saved(first, tip, bundle, seed, True)
    _dst_saved(second, tip, bundle, seed + 1, False)
    absent = runs / "empty"
    absent.mkdir()
    (absent / "summary.json").write_text(canon(dict(label="empty", run_id="run-empty", reward=None)), encoding="utf-8")
    plain = verify_index(db, runs)
    assert "unindexed_grades" not in plain and plain["unindexed_on_disk"] == 3
    expected = dict(saved_pass=1, saved_fail=1, unscored=1, unverified=0)
    report = verify_index(db, runs, unindexed_grades=True)
    assert report["unindexed_grades"] == expected and report["findings_total"] == plain["findings_total"]
    flags = ["--db", str(db), "--runs-dir", str(runs), "--unindexed-grades"]
    with redirect_stdout(StringIO()) as output:
        assert main([*flags, "--strict", "--json"]) == 1
    assert json.loads(output.getvalue()) == report
    assert "saved_pass: 1" in _format_human(report)
    assert "exists" in _dst_cli_error([*flags, "--out", str(first / "summary.json")], 2)
    _dst_corrupt(db, runs, first, seed)
    assert verify_index(db, runs, unindexed_grades=True) == report
    _dst_saved(runs / "clone", tip, bundle, seed, True)
    counts = verify_index(db, runs, unindexed_grades=True)["unindexed_grades"]
    assert counts == dict(expected, saved_pass=0, unverified=2)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in (7, 29):
        scenario = root / f"seed-{seed}"
        db = scenario / "index.db"
        runs = scenario / "runs"
        runs.mkdir(parents=True)
        paths = _dst_seed(db, runs, seed)
        original_db = db.read_bytes()
        clean = verify_index(db, runs)
        assert clean["healthy"] and clean["findings_total"] == 0
        assert clean["run_count"] == clean["disk_count"] == 3
        with redirect_stdout(StringIO()) as output:
            assert main(["--db", str(db), "--runs-dir", str(runs), "--strict", "--json"]) == 0
        assert output.getvalue() == canon(clean) + "\n"
        _dst_faults(db, runs, paths)
        _dst_cli(db, runs, scenario)
        _dst_grades(db, scenario, seed)
        assert db.read_bytes() == original_db


if __name__ == "__main__":
    raise SystemExit(main())
