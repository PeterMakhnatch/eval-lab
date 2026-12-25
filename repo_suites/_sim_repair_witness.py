from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import parallel_repair
from . import repair_witness as w

SEEDS = (211, 404, 2026122503)
SECRET = "output-from-untrusted-process"


def _invoke(args: list[str], returns: list[tuple[int, str]], code: int) -> w.Row:
    calls = []

    def run(root: Path, command: tuple[str, ...]) -> tuple[int, str]:
        assert root.is_dir() and command[0:3] == ("python3", "-ISB", "-c")
        assert command[3] in (w.DATA, w.SEQUENCE) and len(calls) < len(returns) <= 4
        assert not (root / "tests" / "acceptance").exists()
        calls.append(command)
        return returns[len(calls) - 1]

    stdout, stderr = StringIO(), StringIO()
    with patch.object(w.grader, "_run", side_effect=run), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            result = w.main(args)
        except SystemExit as error:
            result = error.code
    assert result == code and SECRET not in stderr.getvalue() + stdout.getvalue()
    if not returns:
        assert not calls and not stdout.getvalue() and code == 2
        return {}
    assert not stderr.getvalue() and len(calls) == len(returns)
    return json.loads(stdout.getvalue())


def _ids(root: Path, rng: random.Random) -> None:
    task = w.grader.TASKS[w.IDS]
    base, changes = parallel_repair.example(task)
    for key, value in (("pair", json.dumps(dict(note=SECRET, files=base))), *changes.items()):
        (root / key).write_text(value)
    args = [w.IDS, "--candidate", str(root / "pair"), "--left", str(root / "left"), "--right", str(root / "right")]
    orders = list(range(0, 8192, 2))
    quiet = list(range(1, 8192, 2))
    prefix = rng.choice([1, rng.randrange(2, 4096), 2049, 4096])
    overlap = list(range(2 * (prefix - 1), 2 * (prefix - 1) + 4096))
    values = [(0, json.dumps(a)) for a in (orders, quiet, overlap)]
    a, b, c = values
    report = _invoke(args, [a, c, a, c], 1)
    assert report["witness"] == dict(reason="duplicate_id", prefix=prefix, value=overlap[0],
                                      order_call=prefix, refund_call=1)
    assert report["status"] == "witness" and report["shared_ids"] == len(set(orders) & set(overlap))
    assert _invoke(args, [c, a, c, a], 1)["witness"]["refund_call"] == prefix
    assert _invoke(args + ["--expect-patch", report["patch"]], [a, b, a, b], 0)["status"] == "not_observed"
    assert _invoke(args, [a, b, a, c], 2)["status"] == "inconsistent"
    for invalid in ([], [True, *orders[1:]], [*orders, 99999], [1, 1, *orders[2:]], [*orders[:-1], 2**63]):
        assert _invoke(args, [(0, json.dumps(invalid))], 2)["status"] == "unmeasured"
    for bad in ((124, SECRET), (0, SECRET), (1, ""), (0, "[" * 1400)):
        assert _invoke(args, [a, bad], 2)["status"] == "unmeasured"
    _invoke(args + ["--expect-patch", "0" * 64], [], 2)
    _invoke([w.IDS, "--demo", "--left", str(root / "left")], [], 2)
    _invoke([w.IDS, "--candidate", str(root / "pair"), "--left", str(root / "right")], [], 2)


def _history() -> list[list[list[object]]]:
    traces: list[list[list[object]]] = []
    for plan in w.PLANS:
        locked = False
        steps: list[list[object]] = []
        for op in plan:
            if op < 2:
                steps.append(["blocked" if locked else "acquired", False])
                locked = True
            else:
                steps.append(["released" if locked else "free", True])
                locked = False
        traces.append(steps)
    return traces


def _locks(root: Path, rng: random.Random) -> None:
    task = w.grader.TASKS[w.LOCK]
    base, _ = parallel_repair.example(task)
    pair = root / "lock"
    pair.write_text(json.dumps(dict(note="", files=base)))
    args = [w.LOCK, "--candidate", str(pair)]
    clean = (0, json.dumps(_history()))
    assert _invoke(args, [clean, clean], 0)["status"] == "not_observed"
    x = rng.randrange(2)
    flipped = _history()
    flipped[w.PLANS.index((x, 1 - x))][1] = ["acquired", False]
    clashing = (0, json.dumps(flipped))
    conflict = _invoke(args, [clashing, clashing], 1)
    assert conflict["witness"]["reason"] == "unexpected_result"
    assert [t["action"] for t in conflict["witness"]["steps"]] == [w.OPS[x], w.OPS[1 - x]]
    assert _invoke(args, [clean, clashing], 2)["status"] == "inconsistent"
    leaked = _history()
    leaked[w.PLANS.index((x, 3 - x))][1][1] = False
    data = (0, json.dumps(leaked))
    assert _invoke(args, [data, data], 1)["witness"]["reason"] == "unexpected_state"
    for error in ("is_directory", "not_directory"):
        trace = _history()
        trace[w.PLANS.index((x, 3 - x))][1] = [error, False]
        data = (0, json.dumps(trace))
        item = _invoke(args, [data, data], 1)["witness"]
        assert item["reason"] == "path_type_error" and item["steps"][-1]["observed"] == error
        assert _invoke(args, [data, clean], 2)["status"] == "inconsistent"
    assert _invoke(args, [(1, SECRET)], 2)["status"] == "unmeasured"
    for bad in (["permission_denied", False], [SECRET, True], ["released", 1], ["blocked", False], ["free"], [None, True]):
        invalid = _history()
        invalid[0][0] = list(bad)
        assert _invoke(args, [(0, json.dumps(invalid))], 2)["status"] == "unmeasured"
    assert _invoke(args, [(0, "[]")], 2)["status"] == "unmeasured"


def simulate(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for seed in SEEDS:
        rng = random.Random(seed)
        _ids(root, rng)
        _locks(root, rng)
