from __future__ import annotations

import argparse
import json
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import attrition

Row = dict[str, Any]
History = tuple[str, ...]
Block = tuple[History, ...]
ARMS = ("lost", "rescue", "solo")
ZERO = {"held", "not_started"}
SCORED = {"pass", "fail"}
PRIVATE = "private_case"
CASES: tuple[Block, ...] = (
    (("timeout", "fail"), ("pass",), ("held",)),
    (("pass",), ("transport_error", "incomplete", "pass"), ("started",)),
    (("fail",), ("timeout", "timeout"), ("not_started",)),
    (("held",), ("pass",), ("answered",)),
    ((), ("fail",), ("invalid",)),
    (("incomplete",), ("transport_error",), ("unmeasured",)),
    (("pass",), ("fail",), ("pass",)),
    (("fail",), ("fail",), ("timeout", "pass")),
    (("pass",), (), ("timeout", "invalid")),
    (("fail",), ("pass",), ("incomplete", "answered")),
)


def _invoke(*args: Path | str, code: int = 0, text: bool = False) -> Row:
    cli = argparse.ArgumentParser()
    attrition.configure(cli)
    argv = [str(a) for a in args] + ([] if text else ["--json"])
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        actual = attrition.run(cli.parse_args(argv))
    assert actual == code, (actual, code)
    for stream in (out.getvalue(), err.getvalue()):
        assert PRIVATE not in stream and all(str(a) not in stream for a in args if isinstance(a, Path))
    assert out.getvalue().strip()
    if text:
        return {}
    report = json.loads(out.getvalue())
    assert isinstance(report, dict)
    return report


def _lines(rows: list[Row]) -> bytes:
    assert len(rows) <= 1024
    return "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows).encode()


def _write(rng: Random, plans: Path, attempts: Path, cases: tuple[Block, ...], arms: tuple[str, ...]) -> None:
    headers, events = [], []
    assert 2 <= len(arms) <= 32 and 1 <= len(cases) <= 32
    for i, block in enumerate(cases):
        case = f"{PRIVATE}_{i}"
        headers.append(dict(case=case, order=rng.sample(arms, len(arms))))
        for name, history in zip(arms, block, strict=True):
            assert len(history) <= 32
            for number, status in enumerate(history, 1):
                events.append(dict(case=case, arm=name, attempt=0 if status in ZERO else number, status=status))
    rng.shuffle(headers)
    rng.shuffle(events)
    plans.write_bytes(_lines(headers))
    attempts.write_bytes(_lines(events))


def _final(history: History) -> str:
    return history[-1] if history else "missing"


def _counts(report: Row, cases: tuple[Block, ...], arms: tuple[str, ...] = ARMS) -> None:
    assert report["plans"] == len(cases) and report["slots"] == len(cases) * len(arms)
    assert set(report["arms"]) == set(arms)
    assert report["complete"] == sum(all(_final(v) in SCORED for v in block) for block in cases)
    measured = 0
    for i, name in enumerate(arms):
        history = [block[i] for block in cases]
        expected = Counter(_final(v) for v in history)
        slot = report["arms"][name]
        assert slot["planned"] == len(cases) and slot["statuses"] == dict(expected)
        assert slot["started"] == sum(bool(seq) and seq[0] not in ZERO for seq in history)
        assert slot["first_attempt"] == dict(Counter(seq[0] for seq in history if seq and seq[0] not in ZERO))
        assert slot["attempts"] == sum(state not in ZERO for seq in history for state in seq)
        assert slot["retries"] == sum(len(seq[1:]) for seq in history)
        assert slot["recovered"] == sum(len(seq) > 1 and _final(seq) in SCORED for seq in history)
        assert slot["measured"] == expected["pass"] + expected["fail"]
        measured += slot["measured"]
    assert report["measured"] == measured


def _pair(result: Row, cases: tuple[Block, ...], baseline: str, candidate: str) -> None:
    options = {"pass": (1,), "fail": (0,)}
    counts: Counter[int] = Counter()
    observed: Counter[tuple[bool, bool]] = Counter()
    low, high = 0, 0
    for block in cases:
        before, after = (_final(block[ARMS.index(k)]) for k in (baseline, candidate))
        observed[before in SCORED, after in SCORED] += 1
        possible = [b - a for a, b in product(options.get(before, (0, 1)), options.get(after, (0, 1)))]
        low += min(possible)
        high += max(possible)
        if len(possible) == 1:
            counts[possible[0]] += 1
    pair = result["pair"]
    assert (pair["baseline"], pair["candidate"]) == (baseline, candidate)
    assert (pair["wins"], pair["losses"], pair["ties"]) == (counts[1], counts[-1], counts[0])
    assert pair["measured"] == counts.total() and pair["net_bounds"] == [low, high]
    assert pair["baseline_only"] == observed[True, False] and pair["candidate_only"] == observed[False, True]
    assert pair["neither"] == observed[False, False]
    assert pair["delta_bounds"] == [low / len(cases), high / len(cases)]
    if counts.total():
        assert abs(pair["observed_delta"] - (counts[1] - counts[-1]) / counts.total()) < 1e-9
    else:
        assert pair["observed_delta"] is None


def _progress(rng: Random, plans: Path, attempts: Path) -> None:
    _write(rng, plans, attempts, CASES, ARMS)
    report = _invoke(plans, attempts, "--pair", "lost", "rescue")
    _counts(report, CASES)
    _pair(report, CASES, "lost", "rescue")
    assert report["pair"]["measured"] > report["complete"]
    first = {row["case"]: row["order"][0] for row in map(json.loads, plans.read_bytes().splitlines())}
    for i, arm in enumerate(ARMS):
        statuses = [_final(v[i]) for k, v in enumerate(CASES) if first[f"{PRIVATE}_{k}"] == arm]
        assert report["arms"][arm]["scheduled_first"] == dict(Counter(statuses))
    attempts.write_bytes(b"".join(reversed(attempts.read_bytes().splitlines(keepends=True))))
    plans.write_bytes(b"".join(reversed(plans.read_bytes().splitlines(keepends=True))))
    again = _invoke(plans, attempts, "--pair", "lost", "rescue", "--strict", code=2)
    assert again["arms"] == report["arms"] and again["pair"] == report["pair"]
    _pair(_invoke(plans, attempts, "--pair", "rescue", "lost"), CASES, "rescue", "lost")
    _invoke(plans, attempts, "--pair", "lost", "rescue", "--strict", code=2, text=True)
    unseen: tuple[Block, ...] = (((), (), ()),)
    _write(rng, plans, attempts, unseen, ARMS)
    absent = _invoke(plans, attempts, "--strict", "--pair", "lost", "rescue", code=2)
    _counts(absent, unseen)
    _pair(absent, unseen, "lost", "rescue")
    no_solo: tuple[Block, ...] = ((("fail",), ("pass",), ()),)
    _write(rng, plans, attempts, no_solo, ARMS)
    partial = _invoke(plans, attempts, "--strict", "--pair", "lost", "rescue", code=2)
    _counts(partial, no_solo)
    _pair(partial, no_solo, "lost", "rescue")
    assert partial["pair"]["net_bounds"] == [1, 1] and partial["complete"] == 0
    limits: tuple[Block, ...] = ((("timeout",) * 31 + ("pass",), ("fail",), ("pass",)),)
    _write(rng, plans, attempts, limits, ARMS)
    full = _invoke(plans, attempts, "--strict")
    assert full.get("pair") is None
    _counts(full, limits)
    _pair(_invoke(plans, attempts, "--strict", "--pair", "lost", "rescue"), limits, "lost", "rescue")


def _reject(plans: Path, attempts: Path, *args: str) -> None:
    try:
        _invoke(plans, attempts, *args)
    except ValueError as error:
        assert all(key not in str(error) for key in (PRIVATE, str(plans), str(attempts)))
    else:
        raise AssertionError("accepted inconsistent attempt evidence")


def _faults(rng: Random, plans: Path, attempts: Path) -> None:
    plan = dict(case=PRIVATE, order=list(ARMS))
    start = dict(case=PRIVATE, arm="lost", attempt=1, status="timeout")
    end = dict(start, attempt=2, status="pass")
    held = dict(start, attempt=0, status="held")
    one = _lines([plan])
    broken = [
        [start, start], [start, dict(start, status="fail")], [end], [start, dict(end, attempt=3)],
        [held, start], [held, dict(held, status="not_started")], [dict(start, status="held")],
        [dict(start, status="not_started")], [dict(start, attempt=0)], [dict(start, attempt=True)],
        [dict(start, attempt=-1)], [dict(start, attempt=33)], [dict(start, case=PRIVATE + "_orphan")],
        [dict(start, arm="other")], [dict(start, status="missing")], [dict(start, status="unexpected")],
        [dict(start, detail=PRIVATE)], [{k: v for k, v in start.items() if k != "status"}],
    ]
    for status in ("answered", "invalid", "unmeasured", "started", "pass", "fail"):
        broken.append([dict(start, status=status), end])
    failures = [(one, _lines(batch)) for batch in broken]
    for order in ([], ["solo"], ["lost", "lost"], ["arm" + str(i) for i in range(33)]):
        failures.append((_lines([dict(plan, order=order)]), b""))
    failures.extend([
        (one * 2, b""), (one + _lines([dict(case=PRIVATE + "_two", order=["lost", "solo"])]), b""),
        (_lines([dict(plan, extra=PRIVATE)]), b""), (b"", b""), (one, b"{"), (b"[]\n", b""),
        (one, b'{"case":1,"case":2}'), (one, b"\xff"),
    ])
    rng.shuffle(failures)
    for headers, events in failures:
        plans.write_bytes(headers)
        attempts.write_bytes(events)
        _reject(plans, attempts)
    plans.write_bytes(one)
    attempts.write_bytes(_lines([start, end]))
    _reject(plans, attempts, "--pair", "lost", "lost")
    _reject(plans, attempts, "--pair", "lost", "absent")
    _reject(plans, attempts, "--demo")
    _reject(plans, plans)


def run_checks(seed: int, root: Path) -> None:
    rng = Random(seed)
    folder = root / f"attrition-{seed}"
    folder.mkdir(parents=True)
    plans, attempts = folder / "plans.jsonl", folder / "attempts.jsonl"
    _progress(rng, plans, attempts)
    _faults(rng, plans, attempts)
    demo = _invoke("--demo")
    assert demo["plans"] > 0 and demo["plans"] * 2 <= demo["slots"]
    assert demo["demo"] and demo == _invoke("--demo", "--strict", code=2)
