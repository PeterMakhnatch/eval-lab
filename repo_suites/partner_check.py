from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import regrade, regrade_diff, replay, replay_prepare, rt_verify, spec
from . import replay_checkpoint as fork
from .rt_common import canon, path_owned, run_git, sha256_text

Row = dict[str, Any]
Tree = dict[str, tuple[str, str]]
SCHEMA = "repo_suites.partner-check.v1"
LIMIT = "These are compatibility checks on saved code. A different valid design can fail with a new partner."
MATCH = ("task", "mode", "orchestration_mode", "base", "config_sha256", "task_sha256", "current_verifier_sha256")
ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError,
          AssertionError, OverflowError, AttributeError, RecursionError)


class Gap(ValueError):
    pass


def _need(ok: bool, reason: str) -> None:
    if not ok:
        raise Gap(reason)


@dataclass(frozen=True)
class Side:
    folder: Path
    info: Row
    task: spec.TaskContent
    tree: Tree
    repo: Path
    last_push: int


def _tip(folder: Path, repo: Path) -> tuple[Tree, list[Row]]:
    rows = replay._rows(folder)
    refs = rows[-1]["data"]["refs"]
    _need(set(refs) == {fork.MAIN} and bool(fork.HEX40.fullmatch(refs[fork.MAIN])), "unsupported_refs")
    fork._import_bundle(folder / "repo.bundle", repo, bare=True)
    tree = rt_verify._tree_entries(repo, refs[fork.MAIN])
    _need(0 < len(tree) <= spec.MAX_FILES and all(mode == "100644" for mode, _ in tree.values()), "unsupported_tree")
    return tree, rows


def _inspect(source: Path, root: Path) -> Side:
    root.mkdir()
    folder, repo = root / "run", root / "tip.git"
    info = replay_prepare.prepare(source, folder)
    _need(info["recorded_reward"] == 1, "original_not_a_stored_pass")
    task, mode = replay._task(folder)
    _need(mode == "team" and len(task.seats) == 2 and info["orchestration_mode"] is not None, "need_two_role_team")
    tree, rows = _tip(folder, repo)
    current, last = info["base"], {}
    for row in rows:
        if row["kind"] != "push":
            continue
        push, seat = row["data"], row["seat"]
        _need(push["ref"] == fork.MAIN and push["old"] == current and seat in task.seats
              and bool(fork.HEX40.fullmatch(push["new"])), "unsupported_push")
        paths = rt_verify._changed_paths(repo, current, push["new"])
        _need(paths is not None and sorted(paths) == sorted(push["paths"]), "different_push_paths")
        _need(all(path_owned(p, task.role_paths[seat]) for p in paths or ()), "owner_mismatch")
        last[seat], current = row["seq"], push["new"]
    _need(current == rows[-1]["data"]["refs"][fork.MAIN] and set(last) == set(task.seats), "incomplete_pushes")
    for name, digest in info["source_sha256"].items():
        (root / name).write_bytes((folder / name).read_bytes())
        _need(fork.file_sha256(root / name) == digest, "changed_snapshot")
    return Side(folder, info, task, tree, repo, last[task.seats[1]])


def _owned(side: Side, role: str) -> Tree:
    return {p: v for p, v in side.tree.items() if path_owned(p, side.task.role_paths[role])}


def _pair(a: Side, b: Side) -> None:
    _need(all(a.info[k] == b.info[k] for k in MATCH), "different_tasks_or_workflows")
    for role in a.task.seats:
        left, right = _owned(a, role), _owned(b, role)
        delta = [p for p in left.keys() | right.keys() if left.get(p) != right.get(p)]
        _need(any(p.endswith(".py") and not p.startswith("tests/") and p not in a.task.hidden_files
                  and not path_owned(p, a.task.protected_prefixes) for p in delta), "unchanged_role")
    for p in a.tree.keys() | b.tree.keys():
        if a.tree.get(p) != b.tree.get(p):
            _need(sum(path_owned(p, a.task.role_paths[s]) for s in a.task.seats) == 1, "ambiguous_difference")


def _changes(a: Side, b: Side, seat: str) -> dict[str, str | None]:
    left, right = _owned(a, seat), _owned(b, seat)
    delta = sorted(p for p in left.keys() | right.keys() if left.get(p) != right.get(p))
    _need(0 < len(delta) <= fork.MAX_SWAP_FILES, "change_count")
    files: dict[str, str | None] = {}
    total = 0
    for path in delta:
        if path not in right:
            files[path] = None
            continue
        oid = right[path][1]
        size = int(run_git(["cat-file", "-s", oid], cwd=b.repo).stdout)
        total += size
        _need(0 <= size <= fork.MAX_TEXT and total <= 8 << 20, "change_size")
        data = run_git(["cat-file", "blob", oid], cwd=b.repo).stdout
        _need(len(data) == size, "blob_size_changed")
        files[path] = data.decode("utf-8")
    return files


def _swap(a: Side, b: Side, root: Path) -> tuple[Path, Tree]:
    seat = a.task.seats[1]
    out = root / "mixed"
    intervention = dict(kind="swap_commit", seat=seat, files=_changes(a, b, seat), mode="overlay")
    fork.fork_with_intervention(a.folder, out, a.last_push, intervention)
    for name in ("summary.json", "reward.json"):
        (out / name).write_bytes((a.folder / name).read_bytes())
    actual, _ = _tip(out, root / "mixed.git")
    expected = {p: v for p, v in a.tree.items() if not path_owned(p, a.task.role_paths[seat])} | _owned(b, seat)
    _need(actual == expected, "mixed_tree_mismatch")
    return out, actual


def _classify(row: Row, checks: set[str]) -> bool:
    _need(row["status"] == "graded" and row["reason"] == "graded", "grade_unavailable")
    runtime = row.get("runtime")
    _need(isinstance(runtime, list) and len(runtime) == 2 and all(isinstance(v, str) and 0 < len(v) <= 128
          and v.isprintable() and v.strip() for v in runtime), "invalid_runtime")
    _need(not regrade_diff.grade_problem(row, row["replayed_reward"]), "invalid_grade")
    _need(set(row["checks"]) == checks and 0 < len(checks) < 32, "incomplete_checks")
    failures, gates = row["failures"], row.get("gates")
    _need(len(failures) < 24 and all(len(f) < 100 for f in failures), "possibly_truncated")
    _need(isinstance(gates, list) and len(gates) < 24 and all(isinstance(f, str) and f in failures
          and not f.startswith(("tamper:", "check_failed:")) for f in gates), "invalid_gate_list")
    assert isinstance(gates, list)
    failed = {f"check_failed:{k}" for k, ok in row["checks"].items() if not ok}
    _need(set(failures) == failed | set(gates), "non_check_failure")
    return not failed


def _cell(side: Side, run: Path, tree: Tree, image: str, timeout: int, baseline: bool) -> Row:
    expected = {name: fork.file_sha256(run / name) for name in side.info["source_sha256"]}
    if baseline:
        _need(expected == side.info["source_sha256"], "original_changed")
    expected["task.json"] = side.info["task_sha256"]

    def select(record: Row, staged: Path) -> bool:
        record["gates"] = None
        record["reason"] = "changed_snapshot"
        return (record["files_sha256"] == {k: expected[k] for k in regrade.guest.FILES}
                and record["summary_sha256"] == expected["summary.json"] and record["stored_reward"] == 1
                and all(record[k] == side.info[k] for k in MATCH if k != "task_sha256"))

    row = regrade._evaluate(run, image, timeout, select)
    if row["status"] != "graded":
        raise Gap(row["reason"] if row["reason"] in ("timeout", "check_timeout", "sandbox_failed",
                  "changed_snapshot", "verifier_error") else "grade_unavailable")
    _need(row["image"] == image and row["source_sha256"] == regrade.guest.source_digest(Path(__file__).parent),
          "grader_changed")
    passed = _classify(row, {item.name for item in side.task.checks})
    _need(not baseline or (passed and not row["failures"] and row["replayed_reward"] == 1), "control_failed")
    return dict(passed=passed, checks=row["checks"], gates=row["gates"], tree_sha256=sha256_text(canon(tree)),
                runtime=row["runtime"], source_sha256=row["source_sha256"], event_head=row["event_head"],
                files_sha256=row["files_sha256"], summary_sha256=row["summary_sha256"])


def _measure(result: Row, local: Path, left: Path, right: Path, image: str, timeout: int) -> None:
    a, b = _inspect(left, local / "a"), _inspect(right, local / "b")
    _pair(a, b)
    pinned = regrade._image(image)
    result.update({k: a.info[k] for k in MATCH})
    result.update(seats=list(a.task.seats), image=pinned, cells={}, historical_verifiers=[
        side.info["historical_verifier_sha256"] for side in (a, b)])
    cells = result["cells"]
    for key, side in (("AA", a), ("BB", b)):
        result["stage"] = key
        cells[key] = _cell(side, side.folder.parent, side.tree, pinned, timeout, True)
    for key, keep, donor in (("AB", a, b), ("BA", b, a)):
        result["stage"] = key
        path, tree = _swap(keep, donor, keep.folder.parent)
        cells[key] = _cell(keep, path, tree, pinned, timeout, False)
    _need(all(cells[k][p] == cells["AA"][p] for k in cells for p in ("runtime", "source_sha256")), "runtime_drift")
    count = sum(cells[k]["passed"] for k in ("AB", "BA"))
    result.update(status="compared", reason=("neither", "one", "both")[count], cross_passes=count, stage="complete")


def partner_check(left: Path, right: Path, image: str, timeout: int = 90) -> Row:
    result: Row = dict(schema=SCHEMA, status="unmeasured", reason="invalid_record", stage="inputs", limitation=LIMIT)
    try:
        _need(__debug__ and 1 <= timeout <= 300, "unsupported_runtime_or_timeout")
        with TemporaryDirectory(prefix="rs-partners-") as raw:
            _measure(result, Path(raw), left, right, image, timeout)
    except Gap as exc:
        result["reason"] = str(exc)
    except ERRORS as exc:
        result["error_type"] = type(exc).__name__
    return result


def _text(row: Row) -> str:
    if row["status"] != "compared":
        return f"Unmeasured at {row['stage']}. Reason {row['reason']}."
    lines = [f"{row['task']}   A = first run   B = second run", "  ".join(row["seats"]) + "   Executable checks"]
    for key in ("AA", "BB", "AB", "BA"):
        cell = row["cells"][key]
        failed = [k for k, ok in cell["checks"].items() if not ok]
        outcome = "pass" if not failed else "fail " + ", ".join(failed)
        lines.append(f"{key[0]}   {key[1]}   {outcome}   separate workflow failures {len(cell['gates'])}")
    return "\n".join([*lines, LIMIT])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="repo-suites partner-check", description="Swap the second role between two passing teams. " + LIMIT)
    parser.add_argument("left", type=Path, help="first original saved run (A)")
    parser.add_argument("right", type=Path, help="second original saved run (B)")
    regrade.add_grade_options(parser)
    args = parser.parse_args(argv)
    report = partner_check(args.left, args.right, args.image, args.timeout)
    print(canon(report) if args.json else _text(report))
    return 0 if report["status"] == "compared" else 2


def run_dst(root: Path) -> None:
    from ._sim_partner import simulate

    simulate(root)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
