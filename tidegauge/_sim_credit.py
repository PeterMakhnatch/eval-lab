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


def _grouped(seed: int, path: Path, report: Callable[..., Row | None], require: Require, capture: Capture) -> None:
    rng = Random(f"{seed}:grouped-credit")
    a = dict(actor=CANARY + "-a", operation=CANARY + "-submit", receipt=CANARY + "-16")
    b = dict(a, actor=CANARY + "-b")
    missing = dict(a, receipt=CANARY + "-17")
    other = dict(a, operation=CANARY + "-preview")
    mix = [(a, "confirmed"), (b, "wrong_actor"), (other, "ambiguous"), (missing, "unobserved"), (a, "confirmed")]
    rng.shuffle(mix)
    hits = [a, a, other, dict(other, actor=b["actor"])]
    rng.shuffle(hits)
    groups = [
        (dict(case="many", complete=True, claims=[c for c, _ in mix], effects=hits), [s for _, s in mix]),
        (dict(case="again", complete=True, claims=[b, missing], effects=[b, missing]), ["confirmed", "confirmed"]),
        (dict(case="none", complete=False, claims=[], effects=[b]), []),
        (dict(case="partial", complete=False, claims=[a, b, missing, other], effects=hits), ["incomplete"] * 4),
    ]
    rng.shuffle(groups)
    _write(path, [row for row, _ in groups])
    result = report("credit-grouped", "credit", [path], options=("--grouped", "--strict"), codes=(1,))
    if result is None:
        return
    expected = [dict(case=r["case"], complete=r["complete"], statuses=labels) for r, labels in groups]
    counts = dict(confirmed=4, wrong_actor=1, ambiguous=1, unobserved=1, incomplete=4, no_claim=1)
    require("credit", "grouped-order-and-counts", result == dict(command="credit", schema="tidegauge.credit.grouped.v1",
            demo=False, runs=4, claims=11, declared_complete=2, counts=counts, cases=expected, note=credit.LIMIT))
    text = capture(["credit", str(path), "--grouped"])
    lines = [f'{status:12} "many" · claim {i}' for i, (_, status) in enumerate(mix, 1)]
    require("credit", "claim-number", text.status == 0 and not text.exception
            and all(line in text.stdout.splitlines() for line in lines) and 'no_claim     "none"' in text.stdout)
    require("credit", "grouped-redacted", CANARY not in text.stdout + text.stderr + json.dumps(result))
    by_name = {r["case"]: r for r, _ in groups}
    for case, code in (("none", 1), ("again", 0), ("partial", 1), ("many", 1)):
        _write(path, [by_name["none"]] + ([] if case == "none" else [by_name[case]]))
        out = capture(["credit", str(path), "--grouped", "--strict", "--json"])
        require("credit", f"grouped-strict-{case}", out.status == code and not out.exception and bool(out.stdout))
    _bad_groups(seed, path, by_name["many"], require, capture)


def _bad_groups(seed: int, path: Path, row: Row, require: Require, capture: Capture) -> None:
    event = row["claims"][0]
    legacy = dict(case="single", complete=True, claim=event, effects=[event])
    invalid = [legacy, dict(row, claim=None), dict(row, claims=None), dict(row, claims=[None]),
               dict(row, claims=event), dict(row, complete=False, claims=[event, None]), dict(row, complete=1),
               dict(row, claims=[dict(event, receipt=False)]), dict(row, claims=[dict(event, extra=CANARY)]),
               dict(row, claims=[], effects=[None]), dict(row, effects=[dict(event, receipt="")]),
               dict(row, claims=[event] * (credit.MAX_CLAIMS_PER_RUN + 1))]
    raw = json.dumps(row).encode()
    duplicate = raw.replace(b'"claims":', b'"claims":[],"claims":', 1)
    faults = [json.dumps(r).encode() for r in invalid] + [duplicate, raw + b"\n" + raw]
    path.write_bytes(faults[seed % len(faults)])
    out = capture(["credit", str(path), "--grouped", "--json"])
    require("credit", "bad-group-fails-closed", out.status == 3 and not out.exception and not out.stdout
            and bool(out.stderr) and CANARY not in out.stderr)
    if seed == 0:
        _write(path, [row])
        for index, opts in enumerate(([str(path)], ["--demo", "--grouped"], ["--grouped"])):
            out = capture(["credit", *opts, "--json"])
            require("credit", f"grouped-file-only-{index}", out.status == 3 and not out.exception
                    and not out.stdout and bool(out.stderr) and CANARY not in out.stderr)
        _limits(path, require, capture)


def _limits(path: Path, require: Require, capture: Capture) -> None:
    assert credit.MAX_CLAIMS_PER_RUN == 1024 and credit.MAX_TOTAL_CLAIMS == 65536
    event = dict(actor="a", operation="b", receipt="c")
    full = [event] * credit.MAX_CLAIMS_PER_RUN
    run = dict(claims=full, complete=True, effects=[event] * credit.MAX_EFFECTS)
    _write(path, [dict(run, case=str(i)) for i in range(64)])
    args = ["credit", str(path), "--grouped", "--strict", "--json"]
    output = capture(args)
    require("credit", "at-claim-limits", output.status == 0 and not output.exception
            and json.loads(output.stdout)["counts"]["confirmed"] == credit.MAX_TOTAL_CLAIMS)
    with path.open("ab") as out:
        out.write(json.dumps(dict(run, case="more", claims=[event])).encode())
    output = capture(args)
    require("credit", "one-over-total", output.status == 3 and not output.exception
            and "line 65" in output.stderr and not output.stdout)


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
    _grouped(seed, root / (CANARY + ".jsonl"), report, require, capture)
