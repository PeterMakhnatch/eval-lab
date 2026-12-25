from __future__ import annotations

import json
import os
from base64 import b64encode
from collections.abc import Callable
from hashlib import sha256
from itertools import product
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import repairs

Require = Callable[..., None]
Capture = Callable[[list[str]], Any]
MARKER = "raw-contents-must-never-be-printed"


def _write(path: Path, rows: list[repairs.Data]) -> None:
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))


def _grid(rng: Random, pattern: str, name: str) -> list[repairs.Data]:
    a, b, c, d, env = (rng.randbytes(32).hex() for _ in range(5))
    cells = [(a, b), (c, b), (a, d), (c, d)]
    return [dict(case=name, stage=stage, status="pass" if tag == "P" else "fail", left=left, right=right, context=env)
            for stage, tag, (left, right) in zip(repairs.STAGES, pattern, cells, strict=True)]


def _expect(pattern: str) -> str:
    if pattern == "FPPF":
        return "reciprocal_failure"
    if pattern == "PPPF":
        return "merge_regression"
    if pattern == "FFFP":
        return "joint_only"
    if pattern[0] == "P":
        return "merged_pass" if pattern[-1] == "P" else "branch_regression"
    if pattern[-1] == "P":
        return "repaired"
    return "unfixed" if pattern == "FFFF" else "one_fix_lost"


def _reject(seed: int, path: Path, row: repairs.Data, require: Require, capture: Capture) -> None:
    mutations = [dict(stage="solo"), dict(context="X" * 64), dict(left=True), dict(status="success"),
                 dict(case="\n"), dict(extra=MARKER), dict(case="x" * 97), dict(right="00")]
    text = json.dumps(row).encode()
    faults = [b"", b"\xff", b"[]", b"[" * 1500, text + b"\n\n", text + b" " * 4097,
              b'{"case":"marker",' + text[1:]]
    faults.extend(json.dumps(row | update).encode() for update in mutations)
    path.write_bytes(faults[seed % len(faults)])
    bad = [path]
    if seed == 0:
        link, pipe, huge = (path.parent / (MARKER + s) for s in ("sym", "pipe", "big"))
        link.symlink_to(path)
        os.mkfifo(pipe)
        with huge.open("wb") as dest:
            dest.truncate(repairs.MAX_INPUT + 1)
        bad.extend([link, pipe, huge])
    for x in bad:
        result = capture(["repairs", str(x)])
        require("repairs", "malformed", result.status == 3 and not result.stdout and
                not result.exception and MARKER not in result.stderr)


def _record(root: Path, rng: Random, require: Require, capture: Capture) -> None:
    files = [root / (MARKER + str(n)) for n in range(3)]
    for p in files:
        p.write_bytes(MARKER.encode() + rng.randbytes(17))
    args = ["repairs", "--record", "C1", "left", "pass", "--inputs", *map(str, files)]
    result = capture(args)
    require("repairs", "capture-ok", result.status == 0 and not result.exception and not result.stderr)
    row = json.loads(result.stdout)
    require("repairs", "exact-inputs", MARKER not in result.stdout and
            all(row[name] == sha256(path.read_bytes()).hexdigest()
                for path, name in zip(files, ("left", "right", "context"), strict=True)))
    for invalid in (args + ["--demo"], args + ["--strict"], args + ["--html"], args[:5], args[:-2] + [args[-3], args[-1]]):
        out = capture(invalid)
        require("repairs", "reject-capture", out.status == 3 and not out.stdout and MARKER not in out.stderr)
    files[2].write_bytes(b"")
    require("repairs", "empty-context", capture(args).status == 3)


def _html(path: Path, rows: list[repairs.Data], require: Require, capture: Capture) -> None:
    args = ["repairs", str(path), "--html", "--strict"]
    _write(path, rows)
    first = capture(args)
    _write(path, list(reversed(rows)))
    require("repairs", "html-stable", capture(args).stdout == first.stdout)
    require("repairs", "html-known", first.status == 1 and first.stdout.count("<details ") == 16
            and first.stdout.count('data-kind="fail"><summary') == 8)
    require("repairs", "html-offline", first.stdout.count("<script>") == 1 and "https:" not in first.stdout
            and MARKER not in first.stdout and "default-src 'none'" in first.stdout)
    script = first.stdout.split("<script>")[1].split("</script>")[0].encode()
    pin = b64encode(sha256(script).digest()).decode()
    require("repairs", "html-csp", f"script-src 'sha256-{pin}'" in first.stdout)
    for row in rows[:5]:
        require("repairs", "html-pins", all(row[k] in first.stdout for k in ("left", "right", "context")))
    example = capture(["repairs", "--demo", "--html", "--strict"])
    require("repairs", "demo-html", example.status == 2 and "Scripted examples" in example.stdout
            and "The combined snapshot does not contain" in example.stdout)
    _write(path, [dict(rows[0], case="<script>" + MARKER)])
    bad = capture(args)
    require("repairs", "html-rejected", bad.status == 3 and not bad.stdout and MARKER not in bad.stderr)


def run_checks(seed: int, root: Path, require: Require, capture: Capture) -> None:
    rng = Random(f"repairs-{seed}")
    path = root / (MARKER + ".jsonl")
    patterns = ["".join(bits) for bits in product("PF", repeat=4)]
    rows = [r for key in patterns for r in _grid(rng, key, key)]
    rows += rng.sample(rows, 5)
    rng.shuffle(rows)
    _write(path, rows)
    args = ["repairs", str(path), "--json", "--strict"]
    result = capture(args)
    require("repairs", "aggregate", result.status == 1 and not result.exception and not result.stderr)
    data = json.loads(result.stdout)
    require("repairs", "all-patterns", {r["case"]: r["outcome"] for r in data["cases"]} ==
            {pattern: _expect(pattern) for pattern in patterns} and data["failed"] == 8 and not data["unverified"])
    rng.shuffle(rows)
    _write(path, rows)
    require("repairs", "order-independent", capture(args).stdout == result.stdout)
    a, b, c, d = _grid(rng, "FPPP", "release")
    _write(path, [a, b, c, d])
    require("repairs", "pass", capture(args).status == 0)
    issues = {
        "context_changed": [a, b, c, dict(d, context="3" * 64)],
        "unisolated_edit": [a, dict(b, right="1" * 64), c, d],
        "wrong_combination": [a, b, c, dict(d, right=a["right"])],
        "missing_stage": [a, b, c],
        "unmeasured": [a, b, c, d, dict(d, status="unknown")],
        "stage_changed": [a, b, c, d, dict(d, left="a" * 64)],
        "conflicting_repeat": [a, b, c, d, dict(d, status="fail")],
    }
    for fault, records in issues.items():
        rng.shuffle(records)
        _write(path, records)
        output = capture(args)
        record = json.loads(output.stdout)["cases"][0]
        require("repairs", fault, output.status == 2 and not output.exception and
                record["outcome"] == "unverified" and fault in record["issues"])
    _html(path, rows, require, capture)
    _reject(seed, path, a, require, capture)
    _record(root, rng, require, capture)
    if seed == 0:
        demo = capture(["repairs", "--demo", "--strict"])
        require("repairs", "demo", demo.status == 2 and "wrong_combination" in demo.stdout and "reciprocal_failure" in demo.stdout)
