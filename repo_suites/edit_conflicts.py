from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import (
    GENESIS,
    ZERO_SHA,
    canon,
    make_row,
    normalize_claim,
    read_chain,
    run_git,
)

SCHEMA = 1
MAX_PUSHES = 1024
MAX_TOUCHES = 16_384
MAX_BLOB_BYTES = 128 << 10
MAX_LINE_VALUES = 200_000
HEX_SHA = re.compile(r"[0-9a-f]{40}")
MAIN = "refs/heads/main"
Version = tuple[str, str]
Origin = tuple[str, int]


@dataclass(frozen=True)
class Push:
    seq: int
    seat: str
    ref: str
    old: str
    new: str
    paths: tuple[str, ...]

    @property
    def origin(self) -> Origin:
        return self.seat, self.seq


@dataclass(frozen=True)
class Change:
    path: str
    before: Version
    after: Version


@dataclass
class FileHistory:
    added: dict[bytes, Origin] = field(default_factory=dict)
    removed: dict[bytes, Origin] = field(default_factory=dict)
    previous: tuple[Push, Change] | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.edit_conflicts",
        description="Audit accepted cross-seat file edits in a native repo-suites run.",
    )
    parser.add_argument("run", type=Path, help="run directory containing events.jsonl and repo.bundle")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="fail on overlap or incomplete evidence")
    parser.add_argument("--out", type=Path, help="write the report to this path instead of stdout")
    return parser


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not HEX_SHA.fullmatch(value):
        raise ValueError("invalid push commit SHA")
    return value


def _push(row: dict[str, Any]) -> Push:
    data = row["data"]
    seat, ref, raw_paths = row["seat"], data.get("ref"), data.get("paths")
    if not isinstance(seat, str) or not seat or ref not in (MAIN, f"refs/heads/seats/{seat}"):
        raise ValueError(f"invalid push identity at seq {row['seq']}")
    if not isinstance(raw_paths, list) or len(raw_paths) > MAX_TOUCHES:
        raise ValueError(f"invalid push paths at seq {row['seq']}")
    if any(not isinstance(path, str) or normalize_claim(path) != path or path.endswith("/") for path in raw_paths):
        raise ValueError(f"invalid push path at seq {row['seq']}")
    if len(set(raw_paths)) != len(raw_paths):
        raise ValueError(f"duplicate push path at seq {row['seq']}")
    old, new = _sha(data.get("old")), _sha(data.get("new"))
    if new in (ZERO_SHA, old):
        raise ValueError(f"invalid push transition at seq {row['seq']}")
    return Push(row["seq"], seat, ref, old, new, tuple(sorted(raw_paths)))


def _load(run: Path) -> tuple[str, list[Push], dict[str, str], bool]:
    rows, error = read_chain(run / "events.jsonl")
    if error or not rows or rows[0]["kind"] != "world_started":
        raise ValueError(f"invalid run event chain: {error or 'missing world_started'}")
    base = _sha(rows[0]["data"].get("base"))
    if base == ZERO_SHA:
        raise ValueError("invalid base commit")
    tips = {MAIN: base}
    pushes: list[Push] = []
    touches = 0
    for row in rows:
        if row["kind"] != "push":
            continue
        push = _push(row)
        if push.old != tips.get(push.ref, ZERO_SHA):
            raise ValueError(f"discontinuous push history at seq {push.seq}")
        tips[push.ref] = push.new
        pushes.append(push)
        touches += len(push.paths)
        if len(pushes) > MAX_PUSHES or touches > MAX_TOUCHES:
            raise ValueError("run exceeds push or file edit limit")
    closed = rows[-1]["kind"] == "world_closed"
    if any(row["kind"] == "world_closed" for row in rows[:-1]):
        raise ValueError("events follow world_closed")
    if closed and rows[-1]["data"].get("refs") != tips:
        raise ValueError("closed refs do not match push history")
    return base, pushes, tips, closed


def _overlaps(pushes: Sequence[Push]) -> list[dict[str, Any]]:
    by_path: dict[str, list[Push]] = defaultdict(list)
    for push in pushes:
        for path in push.paths:
            by_path[path].append(push)
    result = []
    for path, edits in sorted(by_path.items()):
        seats = Counter(push.seat for push in edits)
        if len(seats) < 2:
            continue
        by_ref: dict[str, set[str]] = defaultdict(set)
        for push in edits:
            by_ref[push.ref].add(push.seat)
        result.append({
            "path": path, "seats": sorted(seats), "edits_by_seat": dict(seats),
            "refs": sorted(by_ref), "shared_refs": sorted(ref for ref, owners in by_ref.items() if len(owners) > 1),
            "first_seq": edits[0].seq, "last_seq": edits[-1].seq,
        })
    return result


def _diff(repo: Path, base: str, push: Push) -> list[Change]:
    start = base if push.old == ZERO_SHA else push.old
    fields = run_git([
        "diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", start, push.new,
    ], cwd=repo).stdout.split(b"\0")
    if fields[-1] != b"" or (len(fields) - 1) % 2 or len(fields) > 2 * MAX_TOUCHES + 1:
        raise ValueError(f"invalid diff at seq {push.seq}")
    changes: list[Change] = []
    for index in range(0, len(fields) - 1, 2):
        old_mode, new_mode, old_sha, new_sha, status = fields[index].decode("ascii").split()
        path = fields[index + 1].decode("utf-8")
        if not old_mode.startswith(":") or status not in ("A", "D", "M", "T"):
            raise ValueError(f"unsupported diff at seq {push.seq}")
        changes.append(Change(path, (old_mode[1:], _sha(old_sha)), (new_mode, _sha(new_sha))))
    if sorted(change.path for change in changes) != list(push.paths):
        raise ValueError(f"push paths do not match repository at seq {push.seq}")
    return changes


def _lines(repo: Path, version: Version) -> set[bytes] | None:
    mode, sha = version
    if sha == ZERO_SHA:
        return set()
    if mode not in ("100644", "100755"):
        return None
    size = int(run_git(["cat-file", "-s", sha], cwd=repo).stdout)
    if size > MAX_BLOB_BYTES:
        return None
    data = run_git(["cat-file", "blob", sha], cwd=repo).stdout
    assert len(data) == size
    if b"\0" in data:
        return None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return {hashlib.sha256(line).digest() for line in data.splitlines(keepends=True)}


def _change_lines(
    history: FileHistory, origin: Origin, before: set[bytes], after: set[bytes],
) -> dict[Origin, Counter[str]]:
    lost: dict[Origin, Counter[str]] = defaultdict(Counter)
    transitions = (
        (before - after, history.added, history.removed, "removed_added_lines"),
        (after - before, history.removed, history.added, "restored_deleted_lines"),
    )
    for lines, old, new, reason in transitions:
        for line in lines:
            victim = old.pop(line, None)
            if victim is not None and victim[0] != origin[0]:
                lost[victim][reason] += 1
            new[line] = origin
    return lost


def _clobbers(
    history: FileHistory, push: Push, change: Change, before: set[bytes] | None, after: set[bytes] | None,
) -> list[dict[str, Any]]:
    previous = history.previous
    if previous is not None and previous[1].after != change.before:
        raise ValueError(f"discontinuous file history at seq {push.seq}")
    if before is None or after is None:
        history.added.clear()
        history.removed.clear()
        lost: dict[Origin, Counter[str]] = defaultdict(Counter)
    else:
        lost = _change_lines(history, push.origin, before, after)
    if previous is not None and previous[0].seat != push.seat and change.after == previous[1].before:
        lost[previous[0].origin]["exact_revert"] = 1
    history.previous = (push, change)
    return [
        {
            "path": change.path, "ref": push.ref, "victim_seat": seat, "victim_seq": seq,
            "clobbering_seat": push.seat, "clobbering_seq": push.seq,
            "removed_added_lines": counts["removed_added_lines"],
            "restored_deleted_lines": counts["restored_deleted_lines"],
            "exact_revert": bool(counts["exact_revert"]),
        }
        for (seat, seq), counts in sorted(lost.items())
    ]


def _scan(
    repo: Path, base: str, pushes: Sequence[Push], shared: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    histories: dict[tuple[str, str], FileHistory] = {}
    clobbers: list[dict[str, Any]] = []
    unmeasured = line_values = 0
    for push in pushes:
        for change in _diff(repo, base, push):
            key = push.ref, change.path
            if key not in shared:
                continue
            history = histories.setdefault(key, FileHistory())
            previous_count = len(history.added) + len(history.removed)
            before, after = _lines(repo, change.before), _lines(repo, change.after)
            unmeasured += int(before is None or after is None)
            clobbers.extend(_clobbers(history, push, change, before, after))
            line_values += len(history.added) + len(history.removed) - previous_count
            if line_values > MAX_LINE_VALUES or len(clobbers) > MAX_TOUCHES:
                raise ValueError("run exceeds attribution limit")
    return clobbers, unmeasured


def _bundle_scan(
    bundle: Path, base: str, pushes: Sequence[Push], tips: dict[str, str], shared: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    with tempfile.TemporaryDirectory(prefix="rs-edit-conflicts-") as raw:
        repo = Path(raw) / "candidate.git"
        run_git(["init", "-q", "--bare", str(repo)])
        run_git(["fetch", "-q", str(bundle), "refs/heads/*:refs/heads/*"], cwd=repo)
        refs_output = run_git(["for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"], cwd=repo).stdout
        refs = dict(line.split(" ", 1) for line in refs_output.decode("utf-8").splitlines())
        if refs != tips:
            raise ValueError("bundle refs do not match event history")
        return _scan(repo, base, pushes, shared)


def _seat_totals(pushes: Sequence[Push], clobbers: Sequence[dict[str, Any]]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for push in pushes:
        row = totals.setdefault(push.seat, {"pushes": 0, "file_edits": 0, "work_lost_events": 0,
                                           "work_clobbered_events": 0, "line_values_lost": 0})
        row["pushes"] += 1
        row["file_edits"] += len(push.paths)
    for hit in clobbers:
        victim, editor = totals[hit["victim_seat"]], totals[hit["clobbering_seat"]]
        victim["work_lost_events"] += 1
        victim["line_values_lost"] += hit["removed_added_lines"] + hit["restored_deleted_lines"]
        editor["work_clobbered_events"] += 1
    assert sum(row["work_lost_events"] for row in totals.values()) == len(clobbers)
    return totals


def build_report(run: Path) -> dict[str, Any]:
    assert isinstance(run, Path)
    base, pushes, tips, closed = _load(run)
    overlaps = _overlaps(pushes)
    shared = {(ref, item["path"]) for item in overlaps for ref in item["shared_refs"]}
    bundle = run.resolve() / "repo.bundle"
    bundle_present = bundle.is_file() and not bundle.is_symlink()
    clobbers, unmeasured = _bundle_scan(bundle, base, pushes, tips, shared) if bundle_present else ([], 0)
    findings = []
    if not closed:
        findings.append("run_not_closed")
    if not bundle_present:
        findings.append("bundle_missing")
    if unmeasured:
        findings.append("text_edits_unmeasured")
    complete = not findings
    return {
        "schema": SCHEMA, "run": str(run), "complete": complete, "ok": complete and not overlaps,
        "basis": (
            "accepted pushes; file-level overlap; same-ref exact reversion or distinct line value loss at edit time; "
            "seat loss totals count observed events only"
        ),
        "bundle_present": bundle_present, "findings": findings, "push_count": len(pushes),
        "overlap_count": len(overlaps), "clobber_count": len(clobbers) if bundle_present else None,
        "unmeasured_text_edits": unmeasured if bundle_present else None,
        "overlaps": overlaps, "clobbers": clobbers,
        "seats": _seat_totals(pushes, clobbers),
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Edit conflicts: {report['run']}",
        f"Pushes: {report['push_count']}; overlapping files: {report['overlap_count']}; clobber events: {report['clobber_count']}",
        f"Evidence: {'complete' if report['complete'] else ', '.join(report['findings'])}",
        report["basis"],
    ]
    for item in report["overlaps"]:
        lines.append(f"Overlap: {item['path']} ({', '.join(item['seats'])})")
    for hit in report["clobbers"]:
        lines.append(
            f"Clobber: {hit['path']} {hit['victim_seat']}@{hit['victim_seq']} -> "
            f"{hit['clobbering_seat']}@{hit['clobbering_seq']} "
            f"(removed {hit['removed_added_lines']}, restored {hit['restored_deleted_lines']}, "
            f"exact revert={hit['exact_revert']})"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.run)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            if args.out.resolve() in {args.run.resolve() / name for name in ("events.jsonl", "repo.bundle")}:
                raise ValueError("output must not overwrite run evidence")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _write_events(run: Path, base: str, pushes: Sequence[Push], *, closed: bool = True) -> None:
    run.mkdir(parents=True, exist_ok=True)
    rows = [make_row(GENESIS, 1, 1.0, "world_started", None, {"base": base})]
    tips = {MAIN: base}
    for push in pushes:
        assert push.seq == len(rows) + 1
        rows.append(make_row(rows[-1]["entry_hash"], push.seq, float(push.seq), "push", push.seat, {
            "ref": push.ref, "old": push.old, "new": push.new, "paths": list(push.paths),
        }))
        tips[push.ref] = push.new
    if closed:
        seq = len(rows) + 1
        rows.append(make_row(rows[-1]["entry_hash"], seq, float(seq), "world_closed", None, {"refs": tips}))
    (run / "events.jsonl").write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")


class SimGit:
    def __init__(self, snapshots: dict[str, dict[str, bytes]]) -> None:
        self.snapshots = snapshots
        self.blobs = {self.sha(data): data for tree in snapshots.values() for data in tree.values()}
        self.refs: dict[str, str] = {}

    @staticmethod
    def sha(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()[:40]

    def diff(self, old: str, new: str) -> bytes:
        before, after = self.snapshots[old], self.snapshots[new]
        fields: list[bytes] = []
        for path in sorted(before.keys() | after.keys()):
            if before.get(path) == after.get(path):
                continue
            old_mode, old_sha = ("100644", self.sha(before[path])) if path in before else ("000000", ZERO_SHA)
            new_mode, new_sha = ("100644", self.sha(after[path])) if path in after else ("000000", ZERO_SHA)
            status = "A" if path not in before else "D" if path not in after else "M"
            fields.extend((f":{old_mode} {new_mode} {old_sha} {new_sha} {status}".encode(), path.encode()))
        return b"".join(value + b"\0" for value in fields)

    def __call__(self, args: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
        output = b""
        if args[0] == "init":
            assert list(args[:3]) == ["init", "-q", "--bare"] and cwd is None
        elif args[0] == "fetch":
            assert cwd is not None and args[-1] == "refs/heads/*:refs/heads/*"
            self.refs = json.loads(Path(args[2]).read_text(encoding="utf-8"))
        elif args[0] == "for-each-ref":
            output = "".join(f"{ref} {sha}\n" for ref, sha in sorted(self.refs.items())).encode()
        elif args[0] == "diff":
            assert list(args[1:-2]) == [
                "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "--no-textconv", "-z",
            ]
            output = self.diff(args[-2], args[-1])
        elif args[0] == "cat-file":
            blob = self.blobs[args[2]]
            assert args[1] in ("-s", "blob")
            output = str(len(blob)).encode() + b"\n" if args[1] == "-s" else blob
        else:
            raise AssertionError(f"unexpected simulated git command: {args[0]}")
        return subprocess.CompletedProcess(args, 0, output, b"")


def _dst_fixture(root: Path) -> tuple[Path, str, list[Push], SimGit]:
    run = root / "run"
    base, first, second, third = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
    snapshots = {
        base: {"shared.txt": b"seed\nremove\n", "other.txt": b"old\n"},
        first: {"shared.txt": b"seed\nalpha\n", "other.txt": b"new\n"},
        second: {"shared.txt": b"seed\nalpha\nbeta\n", "other.txt": b"new\n"},
        third: {"shared.txt": b"seed\nremove\nbeta\n", "other.txt": b"old\n"},
    }
    pushes = [
        Push(2, "a", MAIN, base, first, ("other.txt", "shared.txt")),
        Push(3, "b", MAIN, first, second, ("shared.txt",)),
        Push(4, "b", MAIN, second, third, ("other.txt", "shared.txt")),
    ]
    _write_events(run, base, pushes)
    (run / "repo.bundle").write_text(canon({MAIN: third}), encoding="utf-8")
    return run, base, pushes, SimGit(snapshots)


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_model() -> None:
    rng = random.Random(2718)
    for index in range(32):
        path = f"p{index}"
        history = FileHistory()
        before = {b"base\n"}
        value = str(rng.randrange(1, 100_000)).encode() + b"\n"
        start = Push(2, "a", MAIN, "a" * 40, "b" * 40, (path,))
        follow = Push(3, "b", MAIN, "b" * 40, "c" * 40, (path,))
        end = Push(4, "a", MAIN, "c" * 40, "d" * 40, (path,))
        one = ("100644", "1" * 40)
        two = ("100644", "2" * 40)
        three = ("100644", "3" * 40)
        added = before | {value}
        other = added | {b"other\n"}
        assert not _clobbers(history, start, Change(path, one, two), before, added)
        assert not _clobbers(history, follow, Change(path, two, three), added, other)
        hits = _clobbers(history, end, Change(path, three, two), other, added)
        assert len(hits) == 1 and hits[0]["victim_seat"] == "b" and hits[0]["exact_revert"]
        assert hits[0]["removed_added_lines"] == 1 and hits[0]["restored_deleted_lines"] == 0
        parallel = Push(3, "b", "refs/heads/seats/b", ZERO_SHA, "c" * 40, (path,))
        overlap = _overlaps([start, parallel])
        assert len(overlap) == 1 and not overlap[0]["shared_refs"]
        disjoint = Push(3, "b", MAIN, "b" * 40, "c" * 40, ("other",))
        assert not _overlaps([start, disjoint])
        history = FileHistory()
        assert not _clobbers(history, start, Change(path, one, two), None, None)
        hits = _clobbers(history, follow, Change(path, two, one), None, None)
        assert len(hits) == 1 and hits[0]["exact_revert"] and hits[0]["removed_added_lines"] == 0


def _dst_report(report: dict[str, Any]) -> None:
    assert report["complete"] and not report["ok"] and report["overlap_count"] == 2
    assert report["clobber_count"] == 2
    other, shared = report["clobbers"]
    assert other["path"] == "other.txt" and other["exact_revert"]
    assert shared["path"] == "shared.txt" and not shared["exact_revert"]
    for hit in (other, shared):
        assert (hit["victim_seat"], hit["victim_seq"], hit["clobbering_seat"], hit["clobbering_seq"]) == ("a", 2, "b", 4)
        assert hit["removed_added_lines"] == hit["restored_deleted_lines"] == 1
    assert report["seats"]["a"]["line_values_lost"] == 4
    assert report["seats"]["b"]["work_clobbered_events"] == 2
    assert "Clobber: shared.txt a@2 -> b@4" in format_text(report)


def _dst_faults(root: Path, base: str, pushes: list[Push], run: Path) -> None:
    missing = root / "missing"
    _write_events(missing, base, pushes, closed=False)
    report = build_report(missing)
    assert not report["complete"] and report["clobber_count"] is None and report["overlap_count"] == 2
    assert report["findings"] == ["run_not_closed", "bundle_missing"]
    code, output, errors = _capture((str(missing), "--json", "--strict"))
    assert code == 1 and errors == "" and json.loads(output) == report
    code, output, errors = _capture((str(missing),))
    assert code == 0 and "Overlap: shared.txt (a, b)" in output and not errors
    log = missing / "events.jsonl"
    log.write_text(log.read_text(encoding="utf-8").replace('"seat":"a"', '"seat":"z"'), encoding="utf-8")
    code, output, errors = _capture((str(missing),))
    assert code == 2 and not output and "event chain" in errors
    wrong = root / "wrong"
    modified = [Push(pushes[0].seq, "a", MAIN, base, pushes[0].new, ("other.txt",)), *pushes[1:]]
    _write_events(wrong, base, modified)
    (wrong / "repo.bundle").write_bytes((run / "repo.bundle").read_bytes())
    code, output, errors = _capture((str(wrong),))
    assert code == 2 and not output and "push paths do not match" in errors
    (wrong / "repo.bundle").write_text(canon({MAIN: base}), encoding="utf-8")
    code, output, errors = _capture((str(wrong),))
    assert code == 2 and not output and "bundle refs do not match" in errors


def _dst_separate_refs(root: Path, base: str, pushes: Sequence[Push]) -> None:
    run = root / "separate"
    left, right = "refs/heads/seats/a", "refs/heads/seats/b"
    branches = [
        Push(2, "a", left, ZERO_SHA, pushes[0].new, ("other.txt", "shared.txt")),
        Push(3, "b", right, ZERO_SHA, pushes[1].new, ("other.txt", "shared.txt")),
    ]
    _write_events(run, base, branches)
    (run / "repo.bundle").write_text(canon({MAIN: base, left: branches[0].new, right: branches[1].new}), encoding="utf-8")
    report = build_report(run)
    assert report["complete"] and report["overlap_count"] == 2 and report["clobber_count"] == 0
    assert all(not item["shared_refs"] for item in report["overlaps"])


def _dst_cli(root: Path, run: Path, base: str) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--strict" in output and "--json" in output and not errors
    assert "--out" in output
    target = root / "reports" / "conflicts.json"
    code, output, errors = _capture((str(run), "--strict", "--json", "--out", str(target)))
    assert code == 1 and not output and not errors
    text = target.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n"
    _dst_report(report)
    clean = root / "clean"
    _write_events(clean, base, [])
    (clean / "repo.bundle").write_text(canon({MAIN: base}), encoding="utf-8")
    code, output, errors = _capture((str(clean), "--strict", "--json"))
    assert code == 0 and not errors and json.loads(output)["ok"]
    code, output, errors = _capture((str(root / "absent"),))
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        workspace = Path(raw).resolve()
        run, base, pushes, git = _dst_fixture(workspace)
        _dst_model()
        with patch(f"{__name__}.run_git", new=git):
            _dst_faults(workspace, base, pushes, run)
            _dst_separate_refs(workspace, base, pushes)
            _dst_cli(workspace, run, base)


if __name__ == "__main__":
    raise SystemExit(main())
