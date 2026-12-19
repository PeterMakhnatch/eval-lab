from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import partner_check as pc
from . import regrade, replay, spec
from . import replay_checkpoint as fork
from .rt_common import canon, path_owned, run_git, sha256_text

Row = dict[str, Any]
SCHEMA = "repo_suites.repair-check.v1"
RECEIPT = "repo_suites.repair-receipt.v1"
FIXTURES = ("AA", "AB", "BA", "BB")
LIMIT = ("This measures executable checks on a saved combination. "
         "Workflow failures remain separate. A passing edit may still be unnecessary.")


def _read(replacement: Path) -> str:
    with open(replacement, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
        meta = os.fstat(file.fileno())
        pc._need(stat.S_ISREG(meta.st_mode) and 0 < meta.st_size <= fork.MAX_TEXT, "unsupported_replacement")
        raw = file.read(fork.MAX_TEXT + 1)
        end = os.fstat(file.fileno())
        pc._need(meta.st_size == len(raw) == end.st_size and meta.st_mtime_ns == end.st_mtime_ns, "changed_replacement")
    pc._need(b"\0" not in raw, "unsupported_replacement")
    return raw.decode("utf-8")


def _check(side: pc.Side, target: str) -> None:
    task = side.task
    owner, editor = task.seats
    pc._need(target in side.tree and target.endswith(".py") and fork.normalize_claim(target) == target
             and path_owned(target, task.role_paths[editor]) and not path_owned(target, task.role_paths[owner])
             and target not in task.hidden_files and not path_owned(target, task.protected_prefixes)
             and not target.startswith("tests/"), "invalid_target")


def _receipt(a: pc.Side, b: pc.Side, packet: Row) -> str:
    pc._need(packet["view"] in ("recipient", "solo"), "need_editor_view")
    sources = [dict(archive=s.info["source_sha256"], tree=sha256_text(canon(s.tree)),
                    config={k: s.info[k] for k in pc.MATCH}) for s in (a, b)]
    evidence = dict(schema=RECEIPT, packet_sha256=sha256_text(canon(packet) + "\n"), sources=sources)
    return canon(dict(schema=RECEIPT, binding_sha256=sha256_text(canon(evidence)))) + "\n"


def _bind(a: pc.Side, b: pc.Side, files: Sequence[Path], target: str | None) -> Row:
    pc._need(len(files) == 2, "need_receipt_and_packet")
    stamp, raw = (_read(p) for p in files)
    pc._need(len(stamp) <= 256 and len(raw.encode()) <= (64 << 10) + 1, "invalid_view_size")
    packet = json.loads(raw)
    pc._need(isinstance(packet, dict) and isinstance(packet.get("target"), str)
             and raw == canon(packet) + "\n", "invalid_editor_view")
    pc._need(stamp == _receipt(a, b, packet), "view_mismatch")
    _check(b, packet["target"])
    pc._need(target is None or packet["target"] == target, "view_target_mismatch")
    return dict(receipt_sha256=sha256_text(stamp), packet_sha256=sha256_text(raw), view=packet["view"])


def _candidate(side: pc.Side, source: Path, tree: pc.Tree, target: str, code: str, root: Path) -> tuple[Path, pc.Tree]:
    _check(side, target)
    digest = run_git(["hash-object", "--stdin"], data=code.encode(), cwd=side.repo).stdout.decode().strip()
    pc._need(fork.HEX40.fullmatch(digest) is not None and target in tree, "invalid_replacement")
    expected = {**tree, target: ("100644", digest)}
    if expected == tree:
        return source, tree
    out = root / "candidate"
    intervention = dict(kind="swap_commit", seat=side.task.seats[1], files={target: code}, mode="overlay")
    fork.fork_with_intervention(source, out, side.last_push, intervention)
    for name in ("summary.json", "reward.json"):
        (out / name).write_bytes((side.folder / name).read_bytes())
    actual, _ = pc._tip(out, root / "candidate.git")
    pc._need(actual == expected, "replacement_tree_mismatch")
    return out, actual


def _verdict(before: bool, after: bool, changed: bool) -> str:
    if not before:
        return "repaired" if after else "still_failing"
    if not after:
        return "regressed"
    return "passing_edit" if changed else "preserved"


def _compatible(a: pc.Side, b: pc.Side) -> bool:
    same = a.info["source_sha256"] == b.info["source_sha256"]
    if same:
        pc._need(a.tree == b.tree and all(a.info[k] == b.info[k] for k in pc.MATCH), "inconsistent_controls")
    else:
        pc._pair(a, b)
    for side in (a, b):
        closed = replay._rows(side.folder)[-1]["data"]
        pc._need(not spec.hub_config(side.task, "team")["service"] and closed.get("service", {}) == {},
                 "unsupported_service_state")
    return same


def _measure(result: Row, root: Path, a: pc.Side, b: pc.Side, code: str | None, timeout: int) -> None:
    same = _compatible(a, b)
    target = result["target"]
    if code is not None:
        _check(b, target)
    image = regrade._image(result["image"])
    result.update({k: a.info[k] for k in pc.MATCH})
    result.update(image=image, seats=list(a.task.seats), same_source=same)
    cells: Row = {}
    for label, side in (("AA", a), ("BB", b)):
        result["stage"] = label
        cells[label] = pc._cell(side, side.folder.parent, side.tree, image, timeout, True)
    result["stage"] = "before"
    run, tree = (a.folder.parent, a.tree) if same else pc._swap(a, b, root)
    cells["before"] = cells["AA"] if same else pc._cell(a, run, tree, image, timeout, False)
    result["stage"] = "after"
    edited, final = (run, tree) if code is None else _candidate(a, run, tree, target, code, root)
    changed = final != tree
    cells["after"] = pc._cell(a, edited, final, image, timeout, False) if changed else cells["before"]
    pc._need(all(cell[k] == cells["AA"][k] for cell in cells.values()
                 for k in ("runtime", "source_sha256")), "runtime_drift")
    status = _verdict(cells["before"]["passed"], cells["after"]["passed"], changed)
    result.update(cells=cells, status="compared", reason=status, stage="complete", changed=changed)


def _fixture(root: Path, pair: str) -> tuple[Path, Path]:
    from . import _sim_partner as demo

    pc._need(pair in FIXTURES, "invalid_fixture")
    left = demo._trial(root / "first", pair[0], False)
    right = left if pair[0] == pair[1] else demo._trial(root / "second", pair[1], True)
    return left, right


def _demo(root: Path) -> tuple[Path, Path, str, str]:
    from . import _sim_partner as demo

    left, right = _fixture(root, "AB")
    [(target, code)] = demo.GOLD["A"][demo.TASK.seats[1]].items()
    return left, right, target, code


def repair_check(left: Path | None, right: Path | None, image: str, timeout: int, *, demo: bool,
                 target: str | None, replacement: Path | None, fixture: str | None = None,
                 require_view: Sequence[Path] | None = None) -> Row:
    result: Row = dict(schema=SCHEMA, stage="inputs", status="unmeasured", reason="invalid_record", demo=demo, limitation=LIMIT)
    try:
        pc._need(__debug__ and 1 <= timeout <= 300, "unsupported_runtime_or_timeout")
        with TemporaryDirectory(prefix="rs-repair-") as raw:
            root = Path(raw)
            if fixture is not None:
                from .suite_wire_data import IMPORT_PATH

                pc._need(not demo and left is None and right is None and target is None, "unexpected_inputs")
                left, right = _fixture(root, fixture)
                target = IMPORT_PATH if replacement is not None else None
                result["fixture"] = fixture
            if demo:
                pc._need(left is None and right is None and target is None and replacement is None
                         and require_view is None, "unexpected_inputs")
                left, right, target, code = _demo(root)
            else:
                pc._need((replacement is None) == (target is None), "supply_target_and_file")
                code = _read(replacement) if replacement is not None else None
            if left is None or right is None:
                raise pc.Gap("missing_runs")
            a, b = pc._inspect(left, root / "a"), pc._inspect(right, root / "b")
            result.update(image=image, target=target, replacement_sha256=sha256_text(code) if code is not None else None)
            if require_view is not None:
                result["stage"] = "view"
                result["binding"] = _bind(a, b, require_view, target)
                result["stage"] = "inputs"
            _measure(result, root, a, b, code, timeout)
    except pc.Gap as exc:
        result["reason"] = str(exc)
    except pc.ERRORS as exc:
        result["error_type"] = type(exc).__name__
    if result["status"] == "unmeasured":
        for k in ("image", "target", "replacement_sha256"):
            result.pop(k, None)
    return result


def _text(row: Row) -> str:
    if row["status"] != "compared":
        return f"Unmeasured at {row['stage']}. Reason {row['reason']}."
    inputs = "same recording" if row["same_source"] else "crossed recordings"
    candidate = "no replacement" if row["replacement_sha256"] is None else "replacement supplied"
    lines = [f"{row['task']}   {row['reason']}   changed {row['changed']}", f"Inputs   {inputs}   {candidate}"]
    for label in ("AA", "BB", "before", "after"):
        item = row["cells"][label]
        failed = [k for k, ok in item["checks"].items() if not ok]
        status = "fail " + ", ".join(failed) if failed else "pass"
        lines.append(f"{label}   checks {status}   separate workflow failures {len(item['gates'])}")
    return "\n".join([*lines, LIMIT])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="repo-suites repair-check", description="Grade a second-role replacement. " + LIMIT)
    parser.add_argument("left", nargs="?", type=Path, help="run supplying the first role")
    parser.add_argument("right", nargs="?", type=Path, help="run supplying the second role")
    parser.add_argument("--demo", action="store_true", help="grade a scripted repair on the ledger task")
    parser.add_argument("--fixture", choices=FIXTURES, help="grade KEEP or --replacement against a ledger combination")
    parser.add_argument("--target", help="existing Python path owned by the second role")
    parser.add_argument("--replacement", type=Path, help="local file with complete replacement source")
    parser.add_argument("--require-view", type=Path, nargs=2, metavar=("RECEIPT", "PACKET"),
                        help="check the operator receipt and exact worker JSON against both runs before grading")
    regrade.add_grade_options(parser)
    args = parser.parse_args(argv)
    row = repair_check(args.left, args.right, args.image, args.timeout, demo=args.demo, target=args.target,
                       replacement=args.replacement, fixture=args.fixture, require_view=args.require_view)
    print(canon(row) if args.json else _text(row))
    return 0 if row["status"] == "compared" else 2


def run_dst(root: Path) -> None:
    from ._sim_repair import simulate

    simulate(root)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
