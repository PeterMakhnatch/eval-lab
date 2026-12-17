from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import lru_cache
from io import StringIO
from pathlib import Path, PurePosixPath
from stat import S_ISDIR, S_ISREG
from typing import Any

from . import builder, spec, store
from .rt_common import canon

MAX_DATABASE_RUNS = 100_000
MAX_RUNS = 10_000
MAX_RUN_FILES = 20_000
MAX_FILE_BYTES = 256 << 20
MAX_BUNDLE_BYTES = 64 << 20
MAX_BUNDLE_ARTIFACTS = 20_000
SUMMARY_ARTIFACTS = frozenset(("summary.json", "reward.json"))
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_RUN_COLUMNS = (
    "run_key", "label", "run_id", "task", "mode", "reward", "chain_ok", "wal_head",
    "wall_seconds", "tokens_in", "tokens_out", "tool_calls", "near_match_loops",
    "raw_trace_bytes", "stored_trace_bytes",
)
_RUN_MARKERS = ("summary.json", "events.jsonl", "reward.json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify eval-snapshot")
    parser.add_argument("--db", type=Path, help="read-only repo-suites SQLite store")
    parser.add_argument("--runs-dir", type=Path, help="directory containing run artifacts")
    parser.add_argument("--out-dir", type=Path, help="destination for the snapshot bundle")
    parser.add_argument("--verify", type=Path, help="verify a bundle directory or snapshot.json")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when verification fails")
    parser.add_argument("--out", type=Path, help="write the report to this path instead of stdout")
    return parser


def _database_summary(db_path: Path) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        columns = ",".join(_RUN_COLUMNS)
        rows = conn.execute(
            f"SELECT {columns} FROM runs ORDER BY run_key LIMIT ?",
            (MAX_DATABASE_RUNS + 1,),
        ).fetchall()
        if len(rows) > MAX_DATABASE_RUNS:
            raise ValueError(f"database has more than {MAX_DATABASE_RUNS} runs")
        aggregate = conn.execute(
            "SELECT COUNT(*),COUNT(CASE WHEN reward=1 THEN 1 END),"
            "COALESCE(SUM(tokens_in),0),COALESCE(SUM(tokens_out),0) FROM runs"
        ).fetchone()
    assert aggregate is not None
    records = [dict(zip(_RUN_COLUMNS, row, strict=True)) for row in rows]
    return {
        "run_count": aggregate[0],
        "passed": aggregate[1],
        "tokens_in": aggregate[2],
        "tokens_out": aggregate[3],
        "runs": records,
    }


def _safe_relative(value: Any) -> bool:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _run_dirs(runs_dir: Path) -> list[Path]:
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        raise ValueError(f"runs directory not found: {runs_dir}")
    result: list[Path] = []
    visited = 0
    with os.scandir(runs_dir) as entries:
        for entry in entries:
            visited += 1
            if visited > MAX_RUNS:
                raise ValueError(f"runs directory has more than {MAX_RUNS} entries")
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            path = Path(entry.path)
            if any((path / marker).is_file() for marker in _RUN_MARKERS):
                if not _safe_relative(entry.name):
                    raise ValueError(f"non-portable run directory name: {entry.name!r}")
                result.append(path)
    return sorted(result, key=lambda path: path.name)


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _file_record(path: Path, relative: str) -> dict[str, Any]:
    stat = path.stat(follow_symlinks=False)
    if stat.st_size > MAX_FILE_BYTES:
        raise ValueError(f"run artifact exceeds {MAX_FILE_BYTES} bytes: {path}")
    return {"path": relative, "size": stat.st_size, "sha256": _sha256_file(path)}


def _run_files(run_dir: Path) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    stack = [run_dir]
    visited = 0
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_RUN_FILES:
                    raise ValueError(f"run has more than {MAX_RUN_FILES} entries: {run_dir}")
                path = Path(entry.path)
                relative = path.relative_to(run_dir).as_posix()
                if entry.is_symlink():
                    raise ValueError(f"symlink in run artifacts: {path}")
                if entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    result.append(_file_record(path, relative))
                else:
                    raise ValueError(f"non-regular run artifact: {path}")
    return sorted(result, key=lambda item: item["path"])


def _artifact_path(run_name: str, file_path: str) -> str:
    assert _safe_relative(run_name) and _safe_relative(file_path)
    return f"artifacts/{run_name}/{file_path}"


def _runs_summary(runs_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    runs: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    for run_dir in _run_dirs(runs_dir):
        files = _run_files(run_dir)
        runs.append({"name": run_dir.name, "files": files})
        for item in files:
            if item["path"] in SUMMARY_ARTIFACTS:
                artifacts.append({
                    "path": _artifact_path(run_dir.name, item["path"]),
                    "size": item["size"],
                    "sha256": item["sha256"],
                })
    assert len(artifacts) <= MAX_BUNDLE_ARTIFACTS
    return {"run_count": len(runs), "runs": runs}, artifacts


def _rendered_tree(content: spec.TaskContent, mode: str) -> tuple[str, int]:
    files = builder.render_task(content, mode, builder.DEFAULT_TOKEN_SEED, spec.DEFAULT_PROFILE)
    snapshot = {}
    for relative, text in files.items():
        executable = relative.endswith(".sh") or relative == "environment/seat/rs"
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        snapshot[relative] = (executable, digest)
    return builder._snapshot_digest(snapshot), len(files)


@lru_cache(maxsize=1)
def _catalog() -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for content in builder.all_contents():
        for mode in content.modes:
            tree_digest, file_count = _rendered_tree(content, mode)
            entries.append({
                "name": spec.task_dir_name(content, mode),
                "task": content.name,
                "mode": mode,
                "file_count": file_count,
                "tree_sha256": tree_digest,
            })
    entries.sort(key=lambda item: item["name"])
    return {
        "profile": spec.DEFAULT_PROFILE,
        "task_count": len(entries),
        "catalog_sha256": hashlib.sha256(canon(entries).encode("utf-8")).hexdigest(),
        "tasks": entries,
    }


def _copy_summaries(runs_dir: Path, out_dir: Path, runs: dict[str, Any]) -> None:
    for run in runs["runs"]:
        for item in run["files"]:
            if item["path"] not in SUMMARY_ARTIFACTS:
                continue
            source = runs_dir / run["name"] / item["path"]
            relative = _artifact_path(run["name"], item["path"])
            target = out_dir.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)


def export_snapshot(
    db_path: Path | None, runs_dir: Path | None, out_dir: Path
) -> dict[str, Any]:
    assert db_path is None or isinstance(db_path, Path)
    assert runs_dir is None or isinstance(runs_dir, Path)
    assert isinstance(out_dir, Path)
    if runs_dir is not None:
        resolved_runs = runs_dir.resolve()
        resolved_out = out_dir.resolve()
        if resolved_out == resolved_runs or resolved_runs in resolved_out.parents:
            raise ValueError("out-dir must not be inside runs-dir")
    database = _database_summary(db_path) if db_path is not None else None
    runs, artifacts = _runs_summary(runs_dir) if runs_dir is not None else (None, [])
    payload = {
        "schema_version": 1,
        "database": database,
        "runs": runs,
        "catalog": _catalog(),
        "artifacts": artifacts,
    }
    bundle_digest = hashlib.sha256(canon(payload).encode("utf-8")).hexdigest()
    snapshot = {**payload, "bundle_sha256": bundle_digest}
    out_dir.mkdir(parents=True, exist_ok=True)
    if runs_dir is not None and runs is not None:
        _copy_summaries(runs_dir, out_dir, runs)
    (out_dir / "snapshot.json").write_text(canon(snapshot) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "operation": "export",
        "bundle_sha256": bundle_digest,
        "run_count": runs["run_count"] if runs is not None else 0,
        "artifact_count": len(artifacts),
        "catalog_sha256": payload["catalog"]["catalog_sha256"],
    }


def _artifact_entries(document: dict[str, Any], issues: list[str]) -> list[dict[str, Any]]:
    raw = document.get("artifacts")
    if not isinstance(raw, list):
        issues.append("artifacts must be a list")
        return []
    if len(raw) > MAX_BUNDLE_ARTIFACTS:
        issues.append(f"artifacts exceed {MAX_BUNDLE_ARTIFACTS} entries")
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            issues.append(f"artifact {index} is not an object")
            continue
        path, digest, size = item.get("path"), item.get("sha256"), item.get("size")
        valid_path = _safe_relative(path) and path.startswith("artifacts/")
        valid_digest = isinstance(digest, str) and SHA256_RE.fullmatch(digest) is not None
        if not valid_path or not valid_digest or type(size) is not int or size < 0:
            issues.append(f"artifact {index} has invalid metadata")
            continue
        if path in seen:
            issues.append(f"duplicate artifact path: {path}")
            continue
        seen.add(path)
        result.append({"path": path, "sha256": digest, "size": size})
    return result


def _verify_artifacts(root: Path, entries: list[dict[str, Any]], issues: list[str]) -> None:
    for item in entries:
        path = root.joinpath(*PurePosixPath(item["path"]).parts)
        if path.is_symlink() or not path.is_file():
            issues.append(f"missing artifact: {item['path']}")
            continue
        if path.stat().st_size != item["size"]:
            issues.append(f"artifact size mismatch: {item['path']}")
        if _sha256_file(path) != item["sha256"]:
            issues.append(f"artifact digest mismatch: {item['path']}")


def _failed_verification(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "operation": "verify",
        "bundle_sha256": None,
        "artifact_count": 0,
        "issues": [message],
    }


def _resolve_bundle(path: Path) -> tuple[Path, Path]:
    assert isinstance(path, Path)
    info = path.stat()
    if S_ISDIR(info.st_mode):
        return path, path / "snapshot.json"
    if S_ISREG(info.st_mode):
        return path.parent, path
    raise ValueError(f"bundle path must be a directory or regular file: {path}")


def _verify_bundle(path: Path) -> dict[str, Any]:
    root, snapshot_path = _resolve_bundle(path)
    if snapshot_path.is_symlink():
        raise ValueError("snapshot.json must not be a symlink")
    snapshot_info = snapshot_path.stat(follow_symlinks=False)
    if not S_ISREG(snapshot_info.st_mode):
        raise ValueError(f"snapshot.json must be a regular file: {snapshot_path}")
    if snapshot_info.st_size > MAX_BUNDLE_BYTES:
        raise ValueError(f"snapshot.json exceeds {MAX_BUNDLE_BYTES} bytes")
    raw = snapshot_path.read_bytes()
    document = json.loads(raw)
    if not isinstance(document, dict):
        return _failed_verification("snapshot.json must contain an object")
    issues: list[str] = []
    declared = document.get("bundle_sha256")
    if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        issues.append("unsupported schema_version")
    if not isinstance(declared, str) or SHA256_RE.fullmatch(declared) is None:
        issues.append("invalid bundle_sha256")
        declared = None
    payload = {key: value for key, value in document.items() if key != "bundle_sha256"}
    actual = hashlib.sha256(canon(payload).encode("utf-8")).hexdigest()
    if declared != actual:
        issues.append("bundle digest mismatch")
    if raw != (canon(document) + "\n").encode("utf-8"):
        issues.append("snapshot.json is not canonical")
    entries = _artifact_entries(document, issues)
    _verify_artifacts(root, entries, issues)
    return {
        "ok": not issues,
        "operation": "verify",
        "bundle_sha256": declared,
        "artifact_count": len(entries),
        "issues": issues,
    }


def verify_bundle(path: Path) -> dict[str, Any]:
    assert isinstance(path, Path)
    try:
        return _verify_bundle(path)
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return _failed_verification(str(exc))


def _format_report(report: dict[str, Any]) -> str:
    lines = [f"ok: {str(report['ok']).lower()}", f"operation: {report['operation']}"]
    if report.get("bundle_sha256") is not None:
        lines.append(f"bundle_sha256: {report['bundle_sha256']}")
    lines.append(f"artifact_count: {report['artifact_count']}")
    if report["operation"] == "export":
        lines.extend((f"run_count: {report['run_count']}", f"catalog_sha256: {report['catalog_sha256']}"))
    lines.extend(f"issue: {issue}" for issue in report.get("issues", []))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.verify is not None:
            if args.db is not None or args.runs_dir is not None or args.out_dir is not None:
                raise ValueError("--verify cannot be combined with export inputs")
            report = verify_bundle(args.verify)
        else:
            if args.out_dir is None:
                raise ValueError("--out-dir is required for export")
            report = export_snapshot(args.db, args.runs_dir, args.out_dir)
        rendered = canon(report) if args.json else _format_report(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        else:
            sys.stdout.write(rendered + "\n")
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1 if args.strict and not report["ok"] else 0


def _seed_fixture(root: Path) -> tuple[Path, Path]:
    db_path = root / "source.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        conn.execute(
            "INSERT INTO runs(run_key,label,run_id,task,mode,reward,chain_ok,tokens_in,tokens_out) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("run-a", "label-a", "id-a", "api", "team", 1.0, 1, 12, 8),
        )
    run_dir = root / "runs" / "run-a"
    (run_dir / "nested").mkdir(parents=True)
    (run_dir / "summary.json").write_text(canon({"reward": 1.0, "run": "run-a"}) + "\n")
    (run_dir / "reward.json").write_text(canon({"reward": 1.0}) + "\n")
    (run_dir / "events.jsonl").write_text('{"seq":1}\n', encoding="utf-8")
    (run_dir / "nested" / "artifact.txt").write_text("fixed artifact\n", encoding="utf-8")
    return db_path, run_dir.parent


def _tree_bytes(root: Path) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    paths = sorted(path for path in root.rglob("*") if path.is_file())
    assert len(paths) <= 100
    for path in paths:
        result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def _check_help() -> None:
    with redirect_stdout(StringIO()) as out:
        try:
            build_parser().parse_args(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help did not exit")
    text = out.getvalue()
    assert all(flag in text for flag in ("--db", "--runs-dir", "--out-dir", "--verify", "--json", "--strict", "--out"))


def _check_verify_targets(bundle: Path, root: Path, expected_sha: str, seed: int) -> None:
    rng = random.Random(seed)
    clean_before = _tree_bytes(bundle)
    snapshot_file = bundle / "snapshot.json"
    bundle_link = root / "bundle-link"
    bundle_link.symlink_to(bundle.name, target_is_directory=True)
    assert bundle_link.is_symlink() and bundle_link.is_dir()
    for target in (bundle, snapshot_file, bundle_link):
        report = verify_bundle(target)
        assert report["ok"] is True and report["bundle_sha256"] == expected_sha
        assert report["artifact_count"] == 2 and report["issues"] == []
        with redirect_stdout(StringIO()) as out:
            assert main(["--verify", str(target), "--json", "--strict"]) == 0
        payload = json.loads(out.getvalue())
        assert payload["ok"] is True and payload["bundle_sha256"] == expected_sha
    dangling_file = bundle / "dangling.json"
    dangling_file.symlink_to("absent.json")
    dangling_dir = bundle / "dangling-dir"
    dangling_dir.symlink_to("absent-dir", target_is_directory=True)
    snapshot_link = bundle / "link-snapshot.json"
    snapshot_link.symlink_to(snapshot_file.name)
    assert dangling_file.is_symlink() and not dangling_file.exists()
    assert dangling_dir.is_symlink() and not dangling_dir.exists()
    assert snapshot_link.is_symlink() and snapshot_link.is_file()
    during_before = _tree_bytes(bundle)
    bad_targets = (
        bundle / f"missing-{rng.getrandbits(32):08x}.json",
        bundle / "missing.json",
        bundle / "missing-dir",
        dangling_file,
        dangling_dir,
        snapshot_link,
        bundle / "artifacts",
    )
    for target in rng.sample(bad_targets, len(bad_targets)):
        report = verify_bundle(target)
        assert report["ok"] is False and report["bundle_sha256"] is None and report["issues"]
        with redirect_stdout(StringIO()) as out:
            assert main(["--verify", str(target), "--json", "--strict"]) == 1
        payload = json.loads(out.getvalue())
        assert payload["ok"] is False and payload["bundle_sha256"] is None and payload["issues"]
    with redirect_stdout(StringIO()) as out:
        assert main(["--verify", str(bundle / "missing-dir") + "/", "--json", "--strict"]) == 1
    payload = json.loads(out.getvalue())
    assert payload["ok"] is False and payload["bundle_sha256"] is None and payload["issues"]
    assert _tree_bytes(bundle) == during_before
    dangling_file.unlink()
    dangling_dir.unlink()
    snapshot_link.unlink()
    bundle_link.unlink()
    assert _tree_bytes(bundle) == clean_before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db_path, runs_dir = _seed_fixture(root)
    source_before = (db_path.read_bytes(), _tree_bytes(runs_dir))
    first, second = root / "first", root / "second"
    exported = export_snapshot(db_path, runs_dir, first)
    assert exported["ok"] and exported["run_count"] == 1 and exported["artifact_count"] == 2
    export_snapshot(db_path, runs_dir, second)
    assert _tree_bytes(first) == _tree_bytes(second)
    assert verify_bundle(first)["ok"] is True
    with redirect_stdout(StringIO()) as out:
        assert main(["--verify", str(first), "--json", "--strict"]) == 0
    assert json.loads(out.getvalue())["ok"] is True
    for seed in (2026121704, 2026121705):
        _check_verify_targets(first, root, exported["bundle_sha256"], seed)
    third = root / "third"
    report_path = root / "reports" / "export.json"
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
        assert main([
            "--db", str(db_path), "--runs-dir", str(runs_dir), "--out-dir", str(third),
            "--json", "--out", str(report_path),
        ]) == 0
    assert out.getvalue() == "" and json.loads(report_path.read_text())["ok"] is True
    assert (third / "snapshot.json").read_bytes() == (first / "snapshot.json").read_bytes()
    document = json.loads((second / "snapshot.json").read_bytes())
    tampered = second.joinpath(*PurePosixPath(document["artifacts"][0]["path"]).parts)
    tampered.write_bytes(b"tampered\n")
    assert verify_bundle(second)["ok"] is False
    with redirect_stdout(StringIO()) as out:
        assert main(["--verify", str(second), "--json", "--strict"]) == 1
    assert json.loads(out.getvalue())["ok"] is False
    document["database"]["passed"] = 0
    (third / "snapshot.json").write_text(canon(document) + "\n", encoding="utf-8")
    assert verify_bundle(third)["ok"] is False
    _check_help()
    assert source_before == (db_path.read_bytes(), _tree_bytes(runs_dir))


if __name__ == "__main__":
    raise SystemExit(main())
