from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import credit

Row = dict[str, Any]
Require = Callable[..., None]
Capture = Callable[[list[str]], Any]
CANARY = "private-marker"


def _write(path: Path, rows: list[Row]) -> None:
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))


def _runs(rng: Random) -> tuple[list[Row], dict[str, str]]:
    claim = dict(actor=f"agent-{rng.randrange(100)}", operation="post", receipt=CANARY + "-é ")
    other = dict(claim, actor=claim["actor"].upper())
    noise = [dict(claim, operation="Post"), dict(claim, receipt=CANARY + "-e\u0301 "),
             dict(claim, receipt=claim["receipt"].rstrip())]
    rows, expected = [], {}
    for n, (status, complete, c, hits) in enumerate((
        ("confirmed", True, claim, [claim]),
        ("wrong_actor", True, claim, [other]),
        ("ambiguous", True, claim, [other, claim]),
        ("ambiguous", True, claim, [other, dict(other, actor="third")]),
        ("unobserved", True, claim, []),
        ("incomplete", False, claim, [claim]),
        ("incomplete", False, claim, [other]),
        ("no_claim", rng.choice((True, False)), None, [claim]),
    )):
        case = f"run-{n}"
        effects = hits * rng.randint(2, 4) + noise
        rng.shuffle(effects)
        rows.append(dict(case=case, complete=complete, claim=c, effects=effects))
        expected[case] = status
    rng.shuffle(rows)
    return rows, expected


def _fault(seed: int, path: Path, row: Row) -> None:
    event = row["claim"]
    data = json.dumps(row).encode()
    duplicate = data.replace(b'"receipt":', b'"receipt":"other","receipt":', 1)
    faults = [
        b"", data + b"\n" + data, duplicate, data[:-1], data + b"\n\xff", b"[" * 2000 + b"]" * 2000,
        b" " * credit.MAX_LINE + data, data.replace(b'"case":', b'"case":"other","case":'),
        data + b"\n\n", b"null", b'{"case":NaN}',
    ]
    malformed = [
        dict(row, case=""), dict(row, case="a" * 257), dict(row, complete=1),
        dict(row, effects=[event] * (credit.MAX_EFFECTS + 1)), dict(row, claim=dict(event, actor=False)),
        dict(row, claim=None, effects=[dict(event, operation="")]), dict(row, effects=[dict(event, receipt=1)]),
        dict(row, complete=False, claim=dict(event, receipt="x" * 4097)), dict(row, effects=None),
        dict(row, extra=CANARY), dict(row, effects=[dict(event, success=False)]),
        dict(row, claim={"actor": CANARY}), dict(row, claim=dict(event, actor="\ud800")),
    ]
    faults.extend(json.dumps(r).encode() for r in malformed)
    path.write_bytes(faults[seed % len(faults)])


def _invalid(seed: int, root: Path, row: Row, require: Require, capture: Capture) -> None:
    path = root / CANARY
    _fault(seed, path, row)
    paths = [path]
    if seed == 0:
        link, fifo, large = (root / f"{CANARY}-{name}" for name in ("link", "pipe", "large"))
        link.symlink_to(root / "credit.jsonl")
        os.mkfifo(fifo)
        with large.open("wb") as stream:
            stream.truncate(credit.MAX_BYTES + 1)
        many = root / f"{CANARY}-many"
        _write(many, [dict(case=str(i), claim=None, effects=[], complete=True) for i in range(credit.MAX_RUNS + 1)])
        paths.extend((link, fifo, large, many, root, root / f"missing-{CANARY}"))
    for index, source in enumerate(paths):
        out = capture(["credit", str(source), "--json"])
        require("credit", f"clear-data-error-{index}", out.status == 3 and not out.exception
                and bool(out.stderr) and not out.stdout and CANARY not in out.stderr)


def run_checks(seed: int, root: Path, report: Callable[..., Row | None], require: Require, capture: Capture) -> None:
    path = root / "credit.jsonl"
    rows, expected = _runs(Random(f"{seed}:credit"))
    _write(path, rows)
    result = report("credit", "credit", [path], options=("--strict",), codes=(1,))
    if result is None:
        return
    actual = {r["case"]: r["status"] for r in result["cases"]}
    require("credit", "only-exact-within-case", actual == expected and result["runs"] == len(expected))
    counts = {k: list(expected.values()).count(k) for k in credit.STATUSES}
    require("credit", "all-outcomes-counted", result["claims"] == 7 and result["counts"] == counts
            and result["declared_complete"] == sum(r["complete"] for r in rows))
    out = capture(["credit", str(path)])
    require("credit", "report-only-default", out.status == 0 and not out.exception)
    require("credit", "no-receipts", CANARY not in json.dumps(result) + out.stdout + out.stderr)
    by_status = {expected[r["case"]]: r for r in rows}
    _invalid(seed, root, by_status["confirmed"], require, capture)
    status = credit.STATUSES[seed % len(credit.STATUSES)]
    _write(path, [by_status[status]])
    strict = capture(["credit", str(path), "--strict"])
    require("credit", f"strict-{status}", strict.status == int(status != "confirmed") and not strict.exception)
    if seed == 0:
        for i, args in enumerate(([], [str(path), "--demo"])):
            out = capture(["credit", *args])
            require("credit", f"choose-one-source-{i}", out.status == 3 and not out.stdout and not out.exception)
        demo = report("credit-demo", "credit", [], options=("--demo",))
        require("credit", "demo-covers-each-once", demo is not None and demo["demo"]
                and demo["counts"] == dict.fromkeys(credit.STATUSES, 1))
        _write(path, [by_status["confirmed"], by_status["no_claim"]])
        require("credit", "only-explicit-claims", capture(["credit", str(path), "--strict"]).status == 0)
