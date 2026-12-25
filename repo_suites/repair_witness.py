from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Sequence
from itertools import product
from pathlib import Path
from typing import Any

from . import parallel_repair
from . import rescue_grade as grader
from .spec import TaskContent

IDS = "service-id-partition"
LOCK = "shared-log-lock"
BURST = 4096
OPS = ("writer.try_lock", "compactor.try_lock", "writer.unlock", "compactor.unlock")
PLANS = tuple(seq for n in (1, 2) for seq in product(range(4), repeat=n))
DATA = r'''import importlib, json, sys
sys.path.insert(0, "/task")
role = importlib.import_module(sys.argv[1])
gen = role.Allocator(lambda: 0)
values = [gen.next() for _ in range(4096)]
assert all(type(v) is int and 0 <= v < 2**63 for v in values)
print(json.dumps(values, separators=(",", ":")))
'''
ACTIONS = r'''import importlib, sys
sys.path.insert(0, "/task")
module = importlib.import_module(sys.argv[1])
try:
    if sys.argv[2] == "try_lock":
        result = module.try_lock(sys.argv[3])
        assert type(result) is bool
        print("acquired" if result else "blocked")
    else:
        try:
            module.unlock(sys.argv[3])
        except RuntimeError:
            print("free")
        else:
            print("released")
except IsADirectoryError:
    print("is_directory")
except NotADirectoryError:
    print("not_directory")
'''
SEQUENCE = r'''import json, os, subprocess, sys, tempfile
from pathlib import Path

def invoke(root, action):
    name, operation = action.split(".")
    with tempfile.TemporaryFile() as result:
        args = [sys.executable, "-ISB", "-c", sys.argv[1], "applog." + name, operation, str(root)]
        code = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=result, stderr=subprocess.DEVNULL, timeout=4).returncode
        assert code == 0 and result.tell() < 32
        result.seek(0)
        output = result.read(32).decode("ascii")
        assert output in ("acquired\n", "blocked\n", "released\n", "free\n", "is_directory\n", "not_directory\n")
    with os.scandir(root / "locks") as entries:
        empty = next(entries, None) is None
    return [output.strip(), empty]

plans = json.loads(sys.argv[2])
assert len(plans) == 20 and all(0 < len(seq) <= 2 for seq in plans)
results = []
for seq in plans:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "root"
        (root / "locks").mkdir(parents=True)
        results.append([invoke(root, name) for name in seq])
print(json.dumps(results))
'''
Row = dict[str, Any]


def _probe(root: Path, stage: str, argv: Sequence[str]) -> Any:
    code, text = grader._run(root, ("python3", "-ISB", "-c", *argv))
    if code != 0:
        raise _Missing(stage)
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise _Missing(stage) from None


class _Missing(ValueError):
    pass


def _ids(root: Path) -> Row:
    results = []
    for role in ("orders", "refunds"):
        seq = _probe(root, role, (DATA, "idgen." + role))
        if (not isinstance(seq, list) or len(seq) != BURST
                or not all(type(v) is int and 0 <= v < 2**63 for v in seq)
                or any(seq[i - 1] >= seq[i] for i in range(1, BURST))):
            raise _Missing(role)
        results.append(seq)
    orders, refunds = results
    other = {value: i for i, value in enumerate(refunds, start=1)}
    matches = [(max(i, other[v]), v, i, other[v]) for i, v in enumerate(orders, start=1) if v in other]
    result: Row = dict(clock_ms=0, ids_per_service=BURST, shared_ids=len(matches), witness=None,
                       streams=[hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
                                for values in results])
    if matches:
        count, value, order, refund = min(matches)
        assert orders[order - 1] == refunds[refund - 1] == value and max(order, refund) == count
        result["witness"] = dict(reason="duplicate_id", prefix=count, value=value,
                                 order_call=order, refund_call=refund)
    return result


def _trace(plan: tuple[int, ...], steps: Any) -> Row | None:
    if not isinstance(steps, list) or len(steps) != len(plan):
        raise _Missing("lock trace")
    held = False
    trace = []
    first = None
    for op, item in zip(plan, steps, strict=True):
        options = ("blocked", "acquired") if op < 2 else ("released", "free")
        allowed = (*options, "is_directory", "not_directory")
        if not isinstance(item, list) or len(item) != 2 or item[0] not in allowed or type(item[1]) is not bool:
            raise _Missing("lock trace")
        expected = options[0 if held else 1]
        held = op < 2
        trace.append(dict(action=OPS[op], expected=expected, observed=item[0], empty=item[1]))
        reason = "unexpected_result" if item[0] != expected else "unexpected_state" if item[1] == held else None
        if item[0] in ("is_directory", "not_directory"):
            reason = "path_type_error"
        if first is None and reason:
            first = dict(reason=reason, steps=list(trace))
    return first


def _locks(root: Path) -> Row:
    names = [[OPS[i] for i in steps] for steps in PLANS]
    observed = _probe(root, "lock steps", (SEQUENCE, ACTIONS, json.dumps(names)))
    if not isinstance(observed, list) or len(observed) != len(PLANS):
        raise _Missing("lock steps")
    seen = {}
    witness = None
    for plan, steps in zip(PLANS, observed, strict=True):
        candidate = _trace(plan, steps)
        if seen.setdefault(plan[0], steps[0]) != steps[0]:
            raise _Missing("unstable first step")
        if witness is None and candidate:
            witness = candidate
    return dict(depth=2, scripts=len(PLANS), witness=witness,
                observation_sha256=hashlib.sha256(json.dumps(observed).encode()).hexdigest())


def _measure(task: TaskContent, files: dict[str, str]) -> Row:
    with tempfile.TemporaryDirectory(prefix="eval-witness-") as tmp:
        root = Path(tmp) / "task"
        root.mkdir()
        for key, value in {**task.seed_files, **files}.items():
            if Path(key).is_absolute() or ".." in Path(key).parts:
                raise ValueError("invalid task path")
            dest = root / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(value.encode())
            dest.chmod(0o444)
        for folder in root.rglob("*"):
            if folder.is_dir():
                folder.chmod(0o755)
        root.chmod(0o755)
        return _ids(root) if task.name == IDS else _locks(root)


def observe(task: TaskContent, files: dict[str, str], expected: str | None = None) -> Row:
    if task.name not in (IDS, LOCK):
        raise ValueError("unknown task")
    grader._validate_files(task, files)
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    if expected is not None and (not re.fullmatch("[0-9a-fA-F]{64}", expected) or expected.lower() != digest):
        raise ValueError("wrong patch")
    result = dict(schema="eval-lab.repair-witness.v1", task=task.name, patch=digest, image=grader.IMAGE)
    try:
        first = _measure(task, files)
        second = _measure(task, files)
    except _Missing as error:
        return dict(**result, status="unmeasured", stage=str(error))
    if first != second:
        return dict(**result, status="inconsistent")
    return dict(**result, status="witness" if first["witness"] else "not_observed", repeats=2, **first)


def _inputs(task: TaskContent, args: argparse.Namespace) -> dict[str, str]:
    if args.demo:
        base, changes = parallel_repair.example(task)
        return base | {k: v for r in ("left", "right")
                       for k, v in parallel_repair._answer(task, r, changes[r]).items()}
    files = grader.candidate(task, args.candidate)
    for role in ("left", "right"):
        source = getattr(args, role)
        if source:
            files.update(parallel_repair._answer(task, role, parallel_repair._read(source)))
    return files


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m repo_suites.repair_witness", allow_abbrev=False,
        description="Look for a collision in one 4096-ID burst per service at clock zero or an invalid shared lock "
                    "trace of length 1 or 2. Each call to a lock API uses a fresh Python process. Either role may "
                    "release the shared lock. This diagnostic does not replace the suite. No downloads or model calls. "
                    f"Requires the cached Docker image {grader.IMAGE}.",
        epilog="Candidate exits: 1 for a witness, 0 for no witness in scope, 2 for inconclusive or invalid. "
               "A scripted demo exits 0 only when a witness is reproduced.")
    parser.add_argument("task", choices=(IDS, LOCK))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--candidate", type=Path, help="a two-file Rescue candidate")
    source.add_argument("--demo", action="store_true", help="inspect the combined fixes from the parallel repair demo")
    parser.add_argument("--left", type=Path, help="apply the first role's replacement JSON before measuring")
    parser.add_argument("--right", type=Path, help="apply the second role's replacement JSON before measuring")
    parser.add_argument("--expect-patch", help="require the exact patch digest from the selected replay cell")
    args = parser.parse_args(argv)
    if args.demo and (args.left or args.right):
        parser.error("supply replacements with --candidate")
    try:
        task = grader.TASKS[args.task]
        report = observe(task, _inputs(task, args), args.expect_patch)
    except (OSError, RecursionError, TypeError, ValueError, subprocess.SubprocessError):
        parser.error("invalid input, mismatched fingerprint or Docker invocation failed")
    print(json.dumps(report | {"scripted": args.demo}, sort_keys=True))
    if report["status"] not in ("witness", "not_observed"):
        return 2
    return int((report["status"] == "witness") != args.demo)


def run_dst(root: Path) -> None:
    from . import _sim_repair_witness

    _sim_repair_witness.simulate(root)


if __name__ == "__main__":
    raise SystemExit(main())
