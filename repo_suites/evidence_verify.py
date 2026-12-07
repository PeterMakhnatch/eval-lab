from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DEFAULT_LIMIT = 256
MAX_LIMIT = 4096
MAX_DIRECTORY_ENTRIES = 100_000
MAX_METADATA_BYTES = 4 << 20
MAX_TRAJECTORY_BYTES = 64 << 20
MAX_SEATS = 64
NATIVE_MARKERS = ("started.json", "heartbeat.json", "summary.json", "report.json", "events.jsonl")
TRIAL_MARKERS = ("config.json", "lock.json", "result.json")
SOLO_STREAMS = ("solo", "pass1", "pass2", "writer", "reviewer")
FINDING_CODES = (
    "no_evidence",
    "missing_seat_declaration",
    "missing_live_stream",
    "empty_live_stream",
    "invalid_live_stream",
    "missing_trajectory",
    "empty_trajectory",
    "invalid_trajectory",
)


def _limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not 0 < value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_LIMIT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.evidence_verify",
        description="Check pre-stop snapshots for live agent streams and trajectories.",
    )
    parser.add_argument("--root", required=True, type=Path, help="snapshot, job, run, or trial directory")
    parser.add_argument("--limit", type=_limit, default=DEFAULT_LIMIT, help="maximum native runs plus Harbor trials")
    parser.add_argument("--strict", action="store_true", help="exit 1 when evidence is missing or invalid")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report outside the snapshot instead of stdout")
    return parser


def _regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _is_native(directory: Path) -> bool:
    return any(_regular_file(directory / name) for name in NATIVE_MARKERS)


def _is_harbor_trial(directory: Path) -> bool:
    agent = directory / "agent"
    if agent.is_dir() and not agent.is_symlink():
        return True
    parent_is_job = _regular_file(directory.parent / "config.json")
    return parent_is_job and any(_regular_file(directory / name) for name in TRIAL_MARKERS)


def _discover(root: Path, limit: int) -> list[tuple[str, Path]]:
    pending = [root]
    found: list[tuple[str, Path]] = []
    scanned = 0
    while pending:
        directory = pending.pop()
        if _is_native(directory):
            found.append(("native", directory))
        elif _is_harbor_trial(directory):
            found.append(("harbor", directory))
        else:
            with os.scandir(directory) as entries:
                for entry in entries:
                    scanned += 1
                    if scanned > MAX_DIRECTORY_ENTRIES:
                        raise ValueError(f"directory scan exceeds {MAX_DIRECTORY_ENTRIES} entries")
                    if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                        pending.append(Path(entry.path))
        if len(found) > limit:
            raise ValueError(f"discovered evidence records exceed limit {limit}")
    return sorted(found, key=lambda item: item[1].relative_to(root).as_posix())


def _read_object(path: Path) -> dict[str, Any]:
    if not _regular_file(path):
        return {}
    with path.open("rb") as stream:
        data = stream.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ValueError(f"metadata exceeds {MAX_METADATA_BYTES} bytes: {path}")
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON metadata: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"metadata must contain an object: {path}")
    return value


def _seat_names(value: Any) -> list[str]:
    raw = list(value) if isinstance(value, (list, dict)) else []
    names = [item for item in raw[:MAX_SEATS] if isinstance(item, str) and item]
    if len(names) != len(set(names)):
        raise ValueError("declared seat names must be unique")
    for name in names:
        if name.startswith(".") or any(char in name for char in "/\\\0"):
            raise ValueError(f"invalid declared seat name: {name!r}")
    return names


def _declared_seats(run_dir: Path) -> list[str]:
    started = _read_object(run_dir / "started.json")
    heartbeat = _read_object(run_dir / "heartbeat.json")
    summary = _read_object(run_dir / "summary.json")
    report = _read_object(run_dir / "report.json")
    for source in (
        started.get("seats"),
        heartbeat.get("seats"),
        summary.get("seat_models"),
        report.get("seat_models"),
    ):
        names = _seat_names(source)
        if names:
            return names
    return []


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _finding(code: str, root: Path, path: Path, detail: str) -> dict[str, str]:
    assert code in FINDING_CODES
    return {"code": code, "path": _relative(root, path), "detail": detail}


def _file_state(path: Path) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            return "invalid" if path.exists() or path.is_symlink() else "missing"
        size = path.stat().st_size
    except OSError:
        return "invalid"
    return "present" if size > 0 else "empty"


def _stream_state(run_dir: Path, seat: str) -> tuple[str, Path]:
    names = SOLO_STREAMS if seat == "solo" else (seat,)
    paths = [run_dir / f"{name}.stdout.log" for name in names]
    states = [_file_state(path) for path in paths]
    if "present" in states:
        return "present", paths[states.index("present")]
    if "empty" in states:
        return "empty", paths[states.index("empty")]
    if "invalid" in states:
        return "invalid", paths[states.index("invalid")]
    return "missing", paths[0]


def _audit_native(root: Path, run_dir: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    findings: list[dict[str, str]] = []
    seats = _declared_seats(run_dir)
    if not seats:
        findings.append(_finding(
            "missing_seat_declaration", root, run_dir,
            "started.json, heartbeat.json, summary.json, or report.json must declare seats",
        ))
    present = 0
    for seat in seats:
        state, path = _stream_state(run_dir, seat)
        present += state == "present"
        if state != "present":
            code = f"{state}_live_stream"
            findings.append(_finding(code, root, path, f"seat {seat}: live stdout stream is {state}"))
    row = {
        "kind": "native",
        "path": _relative(root, run_dir),
        "expected_streams": len(seats),
        "present_streams": present,
        "ok": not findings,
    }
    return row, findings


def _trajectory_state(path: Path) -> str:
    state = _file_state(path)
    if state != "present":
        return state
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_TRAJECTORY_BYTES + 1)
        if len(data) > MAX_TRAJECTORY_BYTES:
            return "invalid"
        document = json.loads(data)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return "invalid"
    if not isinstance(document, dict) or not isinstance(document.get("steps"), list):
        return "invalid"
    return "present"


def _audit_harbor(root: Path, trial_dir: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    path = trial_dir / "agent" / "trajectory.json"
    state = _trajectory_state(path)
    findings = [] if state == "present" else [_finding(
        f"{state}_trajectory", root, path, f"main agent trajectory is {state}",
    )]
    row = {
        "kind": "harbor",
        "path": _relative(root, trial_dir),
        "trajectory": state,
        "ok": not findings,
    }
    return row, findings


def verify_snapshot(root: Path, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    assert isinstance(root, Path)
    if type(limit) is not int or not 0 < limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"snapshot root not found or not a real directory: {root}")
    root = root.resolve()
    records = _discover(root, limit)
    rows: list[dict[str, Any]] = []
    findings: list[dict[str, str]] = []
    for kind, path in records:
        row, row_findings = _audit_native(root, path) if kind == "native" else _audit_harbor(root, path)
        rows.append(row)
        findings.extend(row_findings)
    if not records:
        findings.append(_finding("no_evidence", root, root, "no native runs or Harbor trials discovered"))
    counts = {code: 0 for code in FINDING_CODES}
    for finding in findings:
        counts[finding["code"]] += 1
    assert sum(counts.values()) == len(findings)
    native_count = sum(row["kind"] == "native" for row in rows)
    harbor_count = len(rows) - native_count
    return {
        "schema": SCHEMA,
        "root": str(root),
        "ok": not findings,
        "record_count": len(rows),
        "native_run_count": native_count,
        "harbor_trial_count": harbor_count,
        "expected_streams": sum(row.get("expected_streams", 0) for row in rows),
        "present_streams": sum(row.get("present_streams", 0) for row in rows),
        "present_trajectories": sum(row.get("trajectory") == "present" for row in rows),
        "finding_count": len(findings),
        "counts": counts,
        "records": rows,
        "findings": findings,
    }


def _format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Evidence verification: {'PASS' if report['ok'] else 'FAIL'}",
        f"root={report['root']}",
        f"records={report['record_count']} native={report['native_run_count']} "
        f"harbor={report['harbor_trial_count']}",
        f"streams={report['present_streams']}/{report['expected_streams']} "
        f"trajectories={report['present_trajectories']}/{report['harbor_trial_count']}",
        f"findings={report['finding_count']}",
    ]
    lines.extend(
        f"{finding['code']} {finding['path']}: {finding['detail']}"
        for finding in report["findings"]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = verify_snapshot(args.root, args.limit)
        if args.out is not None:
            output = args.out.resolve()
            snapshot_root = Path(report["root"])
            if output == snapshot_root or snapshot_root in output.parents:
                raise ValueError("--out must be outside the verified snapshot")
        text = canon(report) if args.json else _format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dst_fixture(root: Path) -> tuple[Path, Path]:
    native = root / "native"
    _write(native / "started.json", canon({"seats": ["alpha", "solo"]}))
    _write(native / "alpha.stdout.log", "{}\n")
    _write(native / "pass1.stdout.log", "{}\n")
    trial = root / "job" / "trial"
    _write(root / "job" / "config.json", "{}")
    _write(trial / "config.json", "{}")
    _write(trial / "agent" / "trajectory.json", canon({"steps": [{"step_id": 1}]}))
    return native, trial


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _expect_value_error(action: Callable[[], Any]) -> None:
    try:
        action()
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def _dst_happy(root: Path) -> tuple[Path, Path]:
    native, trial = _dst_fixture(root)
    report = verify_snapshot(root)
    assert report["ok"] and report["finding_count"] == 0
    assert report["record_count"] == 2 and report["native_run_count"] == 1
    assert report["harbor_trial_count"] == 1 and report["present_trajectories"] == 1
    assert report["expected_streams"] == report["present_streams"] == 2
    assert canon(report) == canon(verify_snapshot(root))
    _expect_value_error(lambda: verify_snapshot(root, limit=1))
    return native, trial


def _dst_native_faults(root: Path, native: Path) -> None:
    stream = native / "alpha.stdout.log"
    original = stream.read_text(encoding="utf-8")
    stream.unlink()
    report = verify_snapshot(root)
    assert not report["ok"] and report["counts"]["missing_live_stream"] == 1
    _write(stream, "")
    report = verify_snapshot(root)
    assert report["counts"]["empty_live_stream"] == 1
    external = root.parent / "external-stream.log"
    _write(external, "outside\n")
    stream.unlink()
    stream.symlink_to(external)
    report = verify_snapshot(root)
    assert report["counts"]["invalid_live_stream"] == 1
    stream.unlink()
    _write(stream, original)
    started = native / "started.json"
    _write(started, "{}")
    report = verify_snapshot(root)
    assert report["counts"]["missing_seat_declaration"] == 1
    assert report["expected_streams"] == report["present_streams"] == 0
    _write(started, canon({"seats": ["alpha", "solo"]}))
    assert verify_snapshot(root)["ok"]


def _dst_harbor_faults(root: Path, trial: Path) -> None:
    trajectory = trial / "agent" / "trajectory.json"
    original = trajectory.read_text(encoding="utf-8")
    trajectory.unlink()
    report = verify_snapshot(root)
    assert report["counts"]["missing_trajectory"] == 1
    _write(trajectory, "")
    report = verify_snapshot(root)
    assert report["counts"]["empty_trajectory"] == 1
    _write(trajectory, "{")
    report = verify_snapshot(root)
    assert report["counts"]["invalid_trajectory"] == 1
    _write(trajectory, "{}")
    assert verify_snapshot(root)["counts"]["invalid_trajectory"] == 1
    _write(trajectory, original)
    assert verify_snapshot(root)["ok"]


def _dst_discovery(root: Path) -> None:
    empty = root / "empty"
    empty.mkdir(parents=True)
    report = verify_snapshot(empty)
    assert not report["ok"] and report["counts"]["no_evidence"] == 1
    incomplete = root / "incomplete"
    _write(incomplete / "job" / "config.json", "{}")
    _write(incomplete / "job" / "trial" / "lock.json", "{}")
    report = verify_snapshot(incomplete)
    assert report["harbor_trial_count"] == 1
    assert report["counts"]["missing_trajectory"] == 1


def _dst_cli(snapshot: Path, output_root: Path) -> None:
    base = ("--root", str(snapshot))
    code, output, errors = _capture(lambda: main((*base, "--json", "--strict")))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    target = output_root / "nested" / "evidence.json"
    code, output, errors = _capture(lambda: main((*base, "--json", "--out", str(target))))
    assert code == 0 and output == errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    native = snapshot / "native"
    (native / "alpha.stdout.log").unlink()
    code, output, errors = _capture(lambda: main(base))
    assert code == 0 and errors == "" and "Evidence verification: FAIL" in output
    code, _, errors = _capture(lambda: main((*base, "--strict")))
    assert code == 1 and errors == ""
    _write(native / "alpha.stdout.log", "{}\n")
    for argv, expected, marker in (
        (("--help",), 0, "--root"),
        ((), 2, "--root"),
        ((*base, "--limit", "0"), 2, "--limit"),
        ((*base, "--limit", "1"), 2, "exceed limit"),
        (("--root", str(output_root / "absent")), 2, "not found"),
        ((*base, "--out", str(snapshot / "report.json")), 2, "outside"),
    ):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == expected and marker in output + errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    snapshot = root / "snapshot"
    native, trial = _dst_happy(snapshot)
    _dst_native_faults(snapshot, native)
    _dst_harbor_faults(snapshot, trial)
    _dst_discovery(root / "discovery")
    _dst_cli(snapshot, root / "output")
    args = build_parser().parse_args(("--root", str(snapshot)))
    assert args.limit == DEFAULT_LIMIT and args.out is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
