from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon, sha256_text

SCHEMA = 1
DEFAULT_STALE_AFTER = 86400.0
DEFAULT_LIMIT = 256
MAX_LIMIT = 4096
MAX_SCAN_ENTRIES = 20_000
MAX_SCAN_DEPTH = 8
MAX_METADATA_FILES = 2048
MAX_METADATA_BYTES = 1 << 20
MAX_CONTAINERS = 4096
MAX_PROCESSES = 16_384
MAX_ERRORS = 32
COMMAND_TIMEOUT = 5.0
TERMINAL_STATES = frozenset(("completed", "crashed", "failed", "finished", "stopped", "timeout"))
METADATA_NAMES = frozenset(("summary.json", "result.json", "run.json", "heartbeat.json"))
WORKDIR_PREFIXES = ("rs-pilot-", "repo-suites-", "rs-orphan-")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,127}")
Loader = Callable[[], list[dict[str, Any]]]
Inventory = dict[str, Any]


def _nonnegative(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return value


def _limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in 1..{MAX_LIMIT}") from exc
    if not 1 <= value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be an integer in 1..{MAX_LIMIT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.orphan_scan",
        description="Emit a read-only cleanup plan for resources left by terminal runs.",
    )
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="run and temporary-file root")
    parser.add_argument("--stale-after", type=_nonnegative, default=DEFAULT_STALE_AFTER, metavar="SECONDS")
    parser.add_argument("--limit", type=_limit, default=DEFAULT_LIMIT, help="maximum emitted actions")
    parser.add_argument("--now", type=_nonnegative, help="fixed scan timestamp for reproducible plans")
    parser.add_argument("--skip-docker", action="store_true", help="do not query Docker")
    parser.add_argument("--skip-processes", action="store_true", help="do not query the process table")
    parser.add_argument("--strict", action="store_true", help="exit 1 on orphans or scan errors")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _docker_containers() -> list[dict[str, Any]]:
    done = subprocess.run(
        ["docker", "ps", "--all", "--format", "{{json .}}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    if done.returncode != 0:
        detail = " ".join(done.stderr.split())[:300]
        raise RuntimeError(f"docker ps exited {done.returncode}: {detail}")
    rows = []
    for index, line in enumerate(done.stdout.splitlines()):
        if index >= MAX_CONTAINERS:
            raise ValueError(f"container limit exceeded: {MAX_CONTAINERS}")
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("docker returned a non-object container row")
        names = row.get("Names") or row.get("Name")
        name = str(names or "").split(",", 1)[0]
        if not name or any(char.isspace() for char in name):
            raise ValueError("docker returned a container without a valid name")
        rows.append({"name": name, "id": str(row.get("ID") or ""), "labels": str(row.get("Labels") or "")})
    return rows


def _processes() -> list[dict[str, Any]]:
    done = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,args="],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    if done.returncode != 0:
        detail = " ".join(done.stderr.split())[:300]
        raise RuntimeError(f"ps exited {done.returncode}: {detail}")
    rows = []
    for index, line in enumerate(done.stdout.splitlines()):
        if index >= MAX_PROCESSES:
            raise ValueError(f"process limit exceeded: {MAX_PROCESSES}")
        parts = line.strip().split(None, 2)
        if not parts:
            continue
        if len(parts) != 3:
            raise ValueError("ps returned a malformed process row")
        rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "command": parts[2]})
    return rows


def _add_error(errors: list[str], message: str) -> None:
    if len(errors) < MAX_ERRORS:
        errors.append(" ".join(message.split())[:500])


def _inventory(root: Path) -> Inventory:
    pending = [(root, 0)]
    directories: list[tuple[Path, float]] = []
    metadata: list[tuple[Path, float]] = []
    locks: list[tuple[Path, float]] = []
    errors: list[str] = []
    seen = 0
    while pending:
        current, depth = pending.pop()
        try:
            with os.scandir(current) as entries:
                children = list(entries)
        except OSError as exc:
            _add_error(errors, f"cannot scan {current}: {exc}")
            continue
        for entry in children:
            seen += 1
            if seen > MAX_SCAN_ENTRIES:
                raise ValueError(f"filesystem entry limit exceeded: {MAX_SCAN_ENTRIES}")
            try:
                if entry.is_symlink():
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if path.name.startswith(WORKDIR_PREFIXES):
                        directories.append((path, entry.stat(follow_symlinks=False).st_mtime))
                    if depth < MAX_SCAN_DEPTH:
                        pending.append((path, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    modified = entry.stat(follow_symlinks=False).st_mtime
                    if path.name in METADATA_NAMES:
                        metadata.append((path, modified))
                    if path.name.endswith(".lock"):
                        locks.append((path, modified))
            except FileNotFoundError:
                continue
            except OSError as exc:
                _add_error(errors, f"cannot inspect {entry.path}: {exc}")
    if len(metadata) > MAX_METADATA_FILES:
        raise ValueError(f"metadata file limit exceeded: {MAX_METADATA_FILES}")
    return {"directories": directories, "metadata": metadata, "locks": locks, "errors": errors}


def _inside(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def _metadata_state(
    rows: Sequence[tuple[Path, float]], errors: list[str]
) -> tuple[dict[str, str], set[Path], dict[Path, float], set[Path]]:
    runs: dict[str, str] = {}
    terminal: set[Path] = set()
    heartbeats: dict[Path, float] = {}
    blocked: set[Path] = set()
    for path, modified in rows:
        try:
            raw = path.read_bytes()
            if len(raw) > MAX_METADATA_BYTES:
                raise ValueError("metadata exceeds size limit")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("metadata must contain an object")
        except (OSError, UnicodeError, ValueError) as exc:
            _add_error(errors, f"invalid metadata {path}: {exc}")
            blocked.add(path.parent)
            continue
        if path.name == "heartbeat.json":
            heartbeats[path.parent] = modified
        status = str(data.get("status") or "").lower()
        is_terminal = path.name == "summary.json" or bool(data.get("finished_at")) or status in TERMINAL_STATES
        if not is_terminal:
            continue
        terminal.add(path.parent)
        raw_id = data.get("run_id") or data.get("id") or path.parent.name
        if isinstance(raw_id, str) and RUN_ID.fullmatch(raw_id):
            runs[raw_id] = str(path.parent)
    return runs, terminal, heartbeats, blocked


def _nearest_heartbeat(path: Path, heartbeats: Mapping[Path, float]) -> float | None:
    for parent in (path, *path.parents[:MAX_SCAN_DEPTH]):
        if parent in heartbeats:
            return heartbeats[parent]
    return None


def _has_ancestor(path: Path, directories: set[Path]) -> bool:
    return any(parent in directories for parent in (path, *path.parents[:MAX_SCAN_DEPTH]))


def _match_run(text: str, runs: Mapping[str, str]) -> str | None:
    for run_id in sorted(runs, key=lambda value: (-len(value), value)):
        if run_id in text:
            return run_id
    return None


def _container_actions(rows: Sequence[Mapping[str, Any]], runs: Mapping[str, str]) -> list[dict[str, Any]]:
    actions = []
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("invalid injected container name")
        run_id = _match_run(name + " " + str(row.get("labels") or ""), runs)
        if run_id is None:
            continue
        actions.append({
            "kind": "container", "target": name, "run_id": run_id,
            "reason": f"terminal run {run_id}",
            "argv": ["docker", "rm", "--force", "--volumes", name],
        })
    return actions


def _self_lineage(rows: Sequence[Mapping[str, Any]]) -> set[int]:
    parents = {row.get("pid"): row.get("ppid") for row in rows}
    lineage = set()
    pid: Any = os.getpid()
    for _ in range(64):
        if type(pid) is not int or pid <= 0 or pid in lineage:
            break
        lineage.add(pid)
        pid = parents.get(pid)
    return lineage


def _process_actions(
    rows: Sequence[Mapping[str, Any]], runs: Mapping[str, str], terminal: set[Path]
) -> list[dict[str, Any]]:
    actions = []
    lineage = _self_lineage(rows)
    for row in rows:
        pid, ppid, command = row.get("pid"), row.get("ppid"), row.get("command")
        if type(pid) is not int or type(ppid) is not int or not isinstance(command, str):
            raise ValueError("invalid injected process row")
        if pid <= 1 or pid in lineage:
            continue
        run_id = _match_run(command, runs)
        directory = next((path for path in sorted(terminal) if str(path) in command), None)
        if run_id is None and directory is None:
            continue
        evidence = run_id or str(directory)
        actions.append({
            "kind": "process", "target": str(pid), "pid": pid, "ppid": ppid,
            "run_id": run_id, "reason": f"process references terminal run {evidence}",
            "command_sha256": sha256_text(command), "argv": ["kill", "-TERM", str(pid)],
        })
    return actions


def _workdir_actions(
    rows: Sequence[tuple[Path, float]], terminal: set[Path], heartbeats: Mapping[Path, float],
    blocked: set[Path], now: float, stale_after: float,
) -> tuple[list[dict[str, Any]], list[Path]]:
    actions: list[dict[str, Any]] = []
    selected: list[Path] = []
    for path, modified in sorted(rows, key=lambda row: (len(row[0].parts), str(row[0]))):
        if any(_inside(path, parent) for parent in selected) or _has_ancestor(path, blocked):
            continue
        heartbeat = _nearest_heartbeat(path, heartbeats)
        terminal_run = _has_ancestor(path, terminal)
        fresh = heartbeat is not None and max(0.0, now - heartbeat) < stale_after
        if fresh and not terminal_run:
            continue
        stale = max(0.0, now - modified) >= stale_after
        if not terminal_run and not stale:
            continue
        selected.append(path)
        reason = "terminal run metadata" if terminal_run else "stale temporary workdir"
        actions.append({
            "kind": "workdir", "target": str(path), "reason": reason,
            "age_seconds": round(max(0.0, now - modified), 3),
            "argv": ["rm", "-rf", "--", str(path)],
        })
    return actions, selected


def _lock_pid(path: Path) -> int | None:
    try:
        raw = path.read_bytes()[:1024].decode("utf-8").strip()
    except (OSError, UnicodeError):
        return None
    try:
        value: Any = json.loads(raw) if raw.startswith("{") else int(raw)
    except (ValueError, json.JSONDecodeError):
        return None
    if isinstance(value, dict):
        value = value.get("pid")
    return value if type(value) is int and value > 1 else None


def _lock_actions(
    rows: Sequence[tuple[Path, float]], terminal: set[Path], heartbeats: Mapping[Path, float],
    blocked: set[Path], live_pids: set[int] | None, workdirs: Sequence[Path], now: float, stale_after: float,
) -> list[dict[str, Any]]:
    actions = []
    for path, modified in sorted(rows, key=lambda row: str(row[0])):
        if any(_inside(path, parent) for parent in workdirs) or _has_ancestor(path.parent, blocked):
            continue
        heartbeat = _nearest_heartbeat(path.parent, heartbeats)
        terminal_run = _has_ancestor(path.parent, terminal)
        fresh = heartbeat is not None and max(0.0, now - heartbeat) < stale_after
        stale = max(0.0, now - modified) >= stale_after
        if (fresh and not terminal_run) or not (terminal_run or stale):
            continue
        pid = _lock_pid(path)
        if pid is not None and (live_pids is None or pid in live_pids):
            continue
        reason = "terminal run lock with no live owner" if terminal_run else "stale lock with no live owner"
        actions.append({
            "kind": "lock", "target": str(path), "pid": pid, "reason": reason,
            "age_seconds": round(max(0.0, now - modified), 3), "argv": ["rm", "-f", "--", str(path)],
        })
    return actions


def scan(
    root: Path, *, stale_after: float = DEFAULT_STALE_AFTER, limit: int = DEFAULT_LIMIT,
    now: float | None = None, skip_docker: bool = False, skip_processes: bool = False,
    docker_loader: Loader | None = None, process_loader: Loader | None = None,
) -> dict[str, Any]:
    assert isinstance(root, Path)
    if not math.isfinite(stale_after) or stale_after < 0:
        raise ValueError("stale_after must be finite and nonnegative")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer in 1..{MAX_LIMIT}")
    if now is None:
        now = time.time()
    if not math.isfinite(now) or now < 0:
        raise ValueError("now must be finite and nonnegative")
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"root must be a real directory: {root}")
    root = root.resolve()
    inventory = _inventory(root)
    errors = list(inventory["errors"])
    runs, terminal, heartbeats, blocked = _metadata_state(inventory["metadata"], errors)
    containers: list[dict[str, Any]] = []
    processes: list[dict[str, Any]] = []
    process_failure = False
    if not skip_docker:
        try:
            containers = (docker_loader or _docker_containers)()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            _add_error(errors, f"container scan failed: {exc}")
    if not skip_processes:
        try:
            processes = (process_loader or _processes)()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            process_failure = True
            _add_error(errors, f"process scan failed: {exc}")
    actions = _container_actions(containers, runs)
    if not skip_processes and not process_failure:
        actions.extend(_process_actions(processes, runs, terminal))
    workdirs, selected = _workdir_actions(
        inventory["directories"], terminal, heartbeats, blocked, now, stale_after
    )
    actions.extend(workdirs)
    live_pids = None if skip_processes or process_failure else {row["pid"] for row in processes}
    actions.extend(_lock_actions(
        inventory["locks"], terminal, heartbeats, blocked, live_pids, selected, now, stale_after
    ))
    actions.sort(key=lambda row: (row["kind"], row["target"]))
    counts = {kind: sum(row["kind"] == kind for row in actions) for kind in ("container", "process", "workdir", "lock")}
    total = len(actions)
    return {
        "schema": SCHEMA, "root": str(root), "generated_at": round(now, 3), "dry_run": True,
        "stale_after_seconds": stale_after, "terminal_run_count": len(terminal),
        "ok": total == 0 and not errors, "orphan_count": total, "counts": counts,
        "action_count": min(total, limit), "truncated": total > limit,
        "actions": actions[:limit], "errors": sorted(errors),
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Repo suites orphan scan",
        f"root={report['root']} dry_run={report['dry_run']} ok={report['ok']}",
        f"orphan_count={report['orphan_count']} action_count={report['action_count']} "
        f"truncated={report['truncated']} terminal_run_count={report['terminal_run_count']}",
    ]
    for kind in ("container", "process", "workdir", "lock"):
        lines.append(f"{kind}_count={report['counts'][kind]}")
    for action in report["actions"]:
        lines.append(
            f"{action['kind']} target={action['target']} reason={action['reason']} "
            f"argv={canon(action['argv'])}"
        )
    lines.extend(f"error={error}" for error in report["errors"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = scan(
            args.root, stale_after=args.stale_after, limit=args.limit, now=args.now,
            skip_docker=args.skip_docker, skip_processes=args.skip_processes,
        )
        text = (canon(report) + "\n") if args.json else format_text(report)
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


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canon(value) + "\n", encoding="utf-8")


def _age(path: Path, now: float, seconds: float) -> None:
    stamp = now - seconds
    os.utime(path, (stamp, stamp))


def _fixture(root: Path) -> tuple[float, list[dict[str, Any]], list[dict[str, Any]]]:
    now = 1_000_000.0
    _write_json(root / "runs/finished/summary.json", {"run_id": "rs-pilot-finished"})
    _write_json(root / "runs/active/heartbeat.json", {"run_id": "rs-pilot-active"})
    _write_json(root / "tmp/rs-pilot-done/summary.json", {"run_id": "rs-pilot-done"})
    _write_json(root / "tmp/rs-pilot-crashed/heartbeat.json", {"run_id": "rs-pilot-crashed"})
    _write_json(root / "tmp/rs-pilot-live/heartbeat.json", {"run_id": "rs-pilot-live"})
    (root / "tmp/rs-pilot-fresh").mkdir(parents=True)
    (root / "locks").mkdir()
    (root / "runs/finished/run.lock").write_text("8101\n", encoding="utf-8")
    (root / "runs/active/run.lock").write_text("8102\n", encoding="utf-8")
    (root / "locks/stale.lock").write_text("8103\n", encoding="utf-8")
    (root / "locks/fresh.lock").write_text("none\n", encoding="utf-8")
    for path in (root / "runs/active/heartbeat.json", root / "tmp/rs-pilot-live/heartbeat.json"):
        _age(path, now, 1)
    for path in (
        root / "tmp/rs-pilot-crashed", root / "tmp/rs-pilot-crashed/heartbeat.json",
        root / "locks/stale.lock",
    ):
        _age(path, now, 500)
    for path in (root / "tmp/rs-pilot-fresh", root / "locks/fresh.lock"):
        _age(path, now, 1)
    containers = [
        {"name": "rs-pilot-finished-seat1", "id": "abc"},
        {"name": "rs-pilot-active-seat1", "id": "def"},
        {"name": "unrelated", "id": "ghi"},
    ]
    processes = [
        {"pid": 8201, "ppid": 1, "command": "worker rs-pilot-finished"},
        {"pid": 8202, "ppid": 1, "command": "worker rs-pilot-active"},
        {"pid": 8102, "ppid": 1, "command": "active lock owner"},
        {"pid": 8203, "ppid": 1, "command": "unrelated worker"},
    ]
    return now, containers, processes


def _dst_happy(root: Path) -> None:
    now, containers, processes = _fixture(root)
    report = scan(
        root, now=now, stale_after=100, docker_loader=lambda: containers,
        process_loader=lambda: processes,
    )
    assert report["ok"] is False and report["errors"] == []
    assert report["counts"] == {"container": 1, "process": 1, "workdir": 2, "lock": 2}
    assert not report["truncated"] and report["action_count"] == report["orphan_count"] == 6
    targets = {(row["kind"], row["target"]) for row in report["actions"]}
    assert ("container", "rs-pilot-active-seat1") not in targets
    assert ("process", "8202") not in targets
    assert all("rs-pilot-live" not in row["target"] for row in report["actions"])
    assert all("fresh" not in row["target"] for row in report["actions"])
    repeat = scan(
        root, now=now, stale_after=100, docker_loader=lambda: containers,
        process_loader=lambda: processes,
    )
    assert canon(report) == canon(repeat)
    bounded = scan(
        root, now=now, stale_after=100, limit=1, docker_loader=lambda: containers,
        process_loader=lambda: processes,
    )
    assert bounded["action_count"] == 1 and bounded["orphan_count"] == 6 and bounded["truncated"]
    assert (root / "tmp/rs-pilot-done").is_dir() and (root / "locks/stale.lock").is_file()


def _dst_faults(root: Path) -> None:
    now = 1_000_000.0
    _write_json(root / "rs-pilot-files/summary.json", {"run_id": "rs-pilot-files"})

    def fail() -> list[dict[str, Any]]:
        raise OSError("injected service fault")

    report = scan(root, now=now, docker_loader=fail, process_loader=fail)
    assert len(report["errors"]) == 2 and report["counts"]["workdir"] == 1
    assert report["counts"]["container"] == report["counts"]["process"] == 0
    (root / "broken").mkdir()
    (root / "broken/summary.json").write_text("{", encoding="utf-8")
    malformed = scan(root, now=now, skip_docker=True, skip_processes=True)
    assert any("invalid metadata" in error for error in malformed["errors"])
    assert not malformed["ok"]


def _dst_cli(root: Path) -> None:
    clean = root / "clean"
    clean.mkdir(parents=True)
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == "" and "--skip-docker" in output and "--strict" in output
    target = root / "reports/plan.json"
    base = ["--root", str(clean), "--now", "1000", "--skip-docker", "--skip-processes"]
    argv = [*base, "--json", "--strict", "--out", str(target)]
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and errors == "" and output == target.read_text(encoding="utf-8")
    assert json.loads(output)["ok"]
    code, text, errors = _capture(lambda: main(base))
    assert code == 0 and errors == "" and "Repo suites orphan scan" in text
    fault_argv = ["--root", str(clean), "--now", "1000", "--json", "--strict", "--skip-processes"]
    with patch("repo_suites.orphan_scan._docker_containers", side_effect=OSError("injected docker fault")):
        code, output, errors = _capture(lambda: main(fault_argv))
    assert code == 1 and errors == "" and len(json.loads(output)["errors"]) == 1
    for bad in (("--limit", "0"), ("--stale-after", "nan"), ("--root", str(root / "missing"))):
        code, output, errors = _capture(lambda bad=bad: main([*bad, "--skip-docker", "--skip-processes"]))
        assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_happy(root / "happy")
    _dst_faults(root / "faults")
    _dst_cli(root / "cli")
    args = build_parser().parse_args(())
    assert args.stale_after == DEFAULT_STALE_AFTER and args.limit == DEFAULT_LIMIT
    assert not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
