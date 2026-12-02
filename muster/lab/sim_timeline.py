from __future__ import annotations

import argparse
import io
import json
import math
import os
import statistics
from collections import Counter
from collections.abc import Iterator
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, Protocol
from unittest.mock import patch

from muster import cli
from muster.commands import timeline as timeline_command
from muster.lab import timeline

_MAX_EVENTS = 80
_MAX_SEATS = 5
_START = 1_795_000_000.0
_WIDTH = 120
_MAX_DROP_SEC = 0.45
_RECORDED = ((2, "no-read-first-act"), (1, "equal-times"))
_STALE_T = ("p3o p3o p3o p3m p4o p4o p4m p1o p1m p1o p1o p1o p1o p1o p2R p2R p3m p3o p3o p3o p2R p2m p2R "
            "p2m p2o p4m p4o p4o p2o p2o p2o p2o p2o p2R p2m p2R -C")
_STALE_T_ACTS = {22: (21, 0, None), 24: (23, 0, 1), 25: (23, 0, 1), 29: (23, 3, 1), 30: (23, 3, 1),
                 31: (23, 3, 1), 32: (23, 3, 1), 33: (23, 3, 1), 35: (34, 0, None)}


class Measured(Protocol):
    seed: int

    def measure(self, step: str) -> AbstractContextManager[None]: ...

    def require(self, step: str, invariant: str, holds: bool, detail: str = "") -> None: ...


def _kind(rng: Random, seat: str | None, method: str) -> str:
    if seat is None:
        return rng.choice(("admin.close", "late.append"))
    return rng.choice(("rules", "msgs", "book") if method == "GET" else ("open", "msg", "claim"))


def _event(rng: Random, seq: int, moment: float, seats: list[str]) -> dict[str, Any]:
    seat = None if rng.random() < 0.08 else rng.choice(seats)
    method = "GET" if seat is not None and rng.random() < 0.5 else rng.choice(("POST", "PUT", "DELETE"))
    ok = rng.random() < (0.85 if method == "GET" else 0.75)
    request = None if method == "GET" else {"n": rng.randint(0, 9), "text": "x" * rng.randint(0, 300)}
    return {"seq": seq, "t": moment, "seat": seat, "kind": _kind(rng, seat, method), "method": method,
            "ok": ok, "status": 200 if ok else rng.choice((400, 403, 409)), "request": request,
            "response": {"ok": ok, "items": list(range(rng.randint(0, 40)))}}


def generate(seed: int) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    rng = Random(f"timeline/{seed}")
    seats = [f"p{number}" for number in range(1, rng.randint(1, _MAX_SEATS) + 1)]
    real = tuple(sorted(rng.sample(seats, rng.randint(1, len(seats)))))
    events: list[dict[str, Any]] = []
    seq, moment, clock = 0, _START + rng.random(), 0.0
    for _ in range(rng.randint(0, _MAX_EVENTS)):
        seq += rng.randint(1, 3)
        step = rng.choice((0.0, 0.0, rng.random() / 100, rng.random() * 5, -rng.random()))
        floor = clock - _MAX_DROP_SEC if events else moment
        moment = round(max(moment + step, floor), 6)
        clock = moment if not events else max(clock, moment)
        events.append(_event(rng, seq, moment, seats))
    return real, events


def _log_text(events: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(event, sort_keys=True) + "\n" for event in events)


def write_trial(directory: Path, real: tuple[str, ...], events: list[dict[str, Any]],
                facts: dict[str, Any]) -> Path:
    (directory / "verifier").mkdir(parents=True)
    host = {"schema": "muster-host-trial/v1", "seats": list(real), **facts}
    (directory / "host.json").write_text(json.dumps(host, sort_keys=True), encoding="utf-8")
    log = directory / "verifier/events.jsonl"
    log.write_text(_log_text(events), encoding="utf-8")
    return log


def command(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = cli.main(["timeline", *args])
        except SystemExit as exit_status:
            assert isinstance(exit_status.code, int)
            status = exit_status.code
    return status, stdout.getvalue(), stderr.getvalue()


def _clocks(events: list[dict[str, Any]]) -> list[float]:
    return [max(float(event["t"]) for event in events[:index + 1]) for index in range(len(events))]


def brute_acts(events: list[dict[str, Any]], real: tuple[str, ...]) -> dict[int, tuple]:
    clocks = _clocks(events)
    rows: dict[int, tuple] = {}
    for index, event in enumerate(events):
        seat = event["seat"]
        if seat not in real or event["method"] == "GET":
            continue
        reads = [other for other in range(index) if events[other]["seat"] == seat
                 and events[other]["method"] == "GET" and events[other]["ok"]]
        if not reads:
            rows[event["seq"]] = (None, None, None, None)
            continue
        last = reads[-1]
        between = [events[other]["kind"] for other in range(last + 1, index)
                   if events[other]["seat"] not in (None, seat) and events[other]["method"] != "GET"]
        rows[event["seq"]] = (events[last]["seq"], round(clocks[index] - clocks[last], timeline.ROUND),
                              len(between), dict(sorted(Counter(between).items())))
    return rows


def brute_runs(events: list[dict[str, Any]], seat: str) -> list[list[int]]:
    runs: list[list[int]] = [[]]
    for event in events:
        if event["seat"] != seat:
            continue
        if event["method"] == "GET":
            if event["ok"]:
                runs.append([])
            continue
        runs[-1].append(event["seq"])
    return [run for run in runs if run]


def brute_seat(events: list[dict[str, Any]], seat: str, acts: dict[int, tuple]) -> dict[str, Any]:
    runs = brute_runs(events, seat)
    mine = [seq for run in runs for seq in run]
    ages = [acts[seq][1] for seq in mine if acts[seq][1] is not None]
    bursts = [run for run in runs if len(run) >= 2]
    inside = [acts[seq][2] for run in bursts for seq in run if acts[seq][2] is not None]
    return {"seat": seat, "acts": len(mine), "bursts": len(bursts),
            "reads": sum(1 for event in events if event["seat"] == seat and event["method"] == "GET"
                         and event["ok"]),
            "acts_missed": sum(1 for seq in mine if (acts[seq][2] or 0) > 0),
            "read_age_median": round(statistics.median(ages), timeline.ROUND) if ages else None,
            "read_age_max": max(ages) if ages else None,
            "longest_burst": max((len(run) for run in bursts), default=0),
            "burst_missed_max": max(inside) if inside else None}


def _check_acts(sim: Measured, step: str, events: list[dict[str, Any]], real: tuple[str, ...],
                rows: list[dict[str, Any]]) -> None:
    expected = brute_acts(events, real)
    sim.require(step, "act-set", [row["seq"] for row in rows] == sorted(expected))
    for row in rows:
        want = expected.get(row["seq"], ("?",) * 4)
        got = (row["read_seq"], row["read_age"], row["missed"], row["missed_kinds"])
        sim.require(step, "read-age-not-negative", row["read_age"] is None or row["read_age"] >= 0)
        sim.require(step, "missed-recount", got == want, f"seq={row['seq']} got={got} want={want}")
    for seat in real:
        groups: dict[int | None, list[int]] = {}
        for row in rows:
            if row["seat"] == seat:
                groups.setdefault(row["burst"], []).append(row["seq"])
        runs = brute_runs(events, seat)
        bursts = [groups[key] for key in sorted(key for key in groups if key is not None)]
        sim.require(step, "bursts-partition", bursts == [run for run in runs if len(run) >= 2]
                    and groups.get(None, []) == [run[0] for run in runs if len(run) == 1], seat)
        lengths = {seq: len(run) if len(run) >= 2 else None for run in runs for seq in run}
        sim.require(step, "burst-length", all(row["burst_len"] == lengths.get(row["seq"])
                                              for row in rows if row["seat"] == seat), seat)


def _check_stale(sim: Measured, directory: Path, real: tuple[str, ...], events: list[dict[str, Any]]) -> None:
    status, text, _ = command(str(directory), "--stale")
    status_json, raw, _ = command(str(directory), "--stale", "--json")
    sim.require("timeline/stale", "exit-0", status == 0 and status_json == 0)
    if status or status_json:
        return
    report = json.loads(raw)
    _check_acts(sim, "timeline/stale", events, real, report["acts"])
    acts = brute_acts(events, real)
    for row in report["seats"]:
        mine = [act for act in report["acts"] if act["seat"] == row["seat"]]
        sim.require("timeline/stale", "seat-sums", row["acts"] == len(mine)
                    and row["acts_missed"] == sum(1 for act in mine if (act["missed"] or 0) > 0))
        expected = brute_seat(events, row["seat"], acts)
        sim.require("timeline/stale", "seat-recount", row == expected, f"{row} != {expected}")
    sim.require("timeline/stale", "seat-rows", [row["seat"] for row in report["seats"]] == list(real))
    scripted = sorted({e["seat"] for e in events if e["seat"] is not None and e["seat"] not in real})
    sim.require("timeline/stale", "seat-roles", report["real"] == list(real) and report["scripted"] == scripted)
    sim.require("timeline/stale", "json-text-same", timeline_command.stale_text(report) == text)
    sim.require("timeline/stale", "same-output", command(str(directory), "--stale") == (0, text, ""))


def _check_events(sim: Measured, rng: Random, directory: Path, events: list[dict[str, Any]]) -> None:
    seats = sorted({event["seat"] for event in events if event["seat"] is not None})
    chosen = rng.sample(seats, rng.randint(0, len(seats)))
    bounds = sorted(rng.randint(0, 2 * _MAX_EVENTS) for _ in range(2))
    flags = [*(part for seat in chosen for part in ("--seat", seat)), "--from", str(bounds[0]),
             "--to", str(bounds[1]), "--width", str(_WIDTH)]
    status, text, _ = command(str(directory), *flags)
    status_json, raw, _ = command(str(directory), *flags, "--json")
    sim.require("timeline/events", "exit-0", status == 0 and status_json == 0)
    rows = [json.loads(line) for line in raw.splitlines()]
    want = [event["seq"] for event in events if (not chosen or event["seat"] in chosen)
            and bounds[0] <= event["seq"] <= bounds[1]]
    sim.require("timeline/events", "filter", [row["seq"] for row in rows] == want)
    sim.require("timeline/events", "json-text-same", timeline_command.event_text(rows, _WIDTH) == text
                and len(text.splitlines()) == len(rows) + 1)
    sim.require("timeline/events", "width", all(len(line) <= _WIDTH for line in text.splitlines()))
    clocks = dict(zip((event["seq"] for event in events), _clocks(events), strict=True))
    start = _clocks(events)[0] if events else 0.0
    sim.require("timeline/events", "at", all(row["at"] == round(clocks[row["seq"]] - start, timeline.ROUND)
                                             and row["at"] >= 0 for row in rows))


def _input_case(sim: Measured, root: Path, args: argparse.Namespace, name: str,
                expected: str | list[tuple[int, float, float]]) -> None:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = timeline_command.run(args)
    text, error = stdout.getvalue().replace(str(root), "<root>"), stderr.getvalue().replace(str(root), "<root>")
    if isinstance(expected, str):
        holds = status == 2 and not text and error.startswith(f"muster: timeline: {expected}")
    else:
        try:
            actual = [(row["seq"], row["t"], row["at"]) for row in map(json.loads, text.splitlines())]
            holds = status == 0 and not error and actual == expected
        except (ValueError, KeyError, TypeError):
            holds = False
    detail = "" if holds else f"expected={expected!r} status={status} output={text!r} error={error!r}"
    sim.require("timeline/errors", name, holds, detail)


def _broken(sim: Measured, root: Path, rng: Random) -> None:
    bare = root / "bare"
    parser = argparse.ArgumentParser()
    timeline_command.configure(parser)
    args = parser.parse_args([str(bare), "--json"])
    site = "<root>/bare"
    _input_case(sim, root, args, "no-host-json", f"{site}: no host.json")
    seat = f"p{rng.randint(1, _MAX_SEATS)}"
    high = _START + rng.randint(1, 1000) / 8
    boundary = high - 0.5
    seqs = (-rng.randint(3, 100), -2, -1, rng.randint(0, 100))
    times = (high - 2.0, high, high - 0.25, boundary)
    events = [_event(rng, seq, t, [seat]) for seq, t in zip(seqs, times, strict=True)]
    log = write_trial(bare, (seat,), events, {})
    log.unlink()
    _input_case(sim, root, args, "no-event-log", f"{site}: no event log")
    inside, beyond = math.nextafter(boundary, math.inf), math.nextafter(boundary, -math.inf)
    generator_floor = high - _MAX_DROP_SEC
    for name, moment in (("generator-inside", math.nextafter(generator_floor, math.inf)),
                         ("generator-beyond", math.nextafter(generator_floor, -math.inf)),
                         ("clock-inside", inside), ("clock-equal", boundary)):
        events[-1]["t"] = moment
        log.write_text(_log_text(events), encoding="utf-8")
        accepted = [(seq, t, at) for seq, t, at in zip(seqs, (*times[:-1], moment), (0.0, 2.0, 2.0, 2.0), strict=True)]
        _input_case(sim, root, args, name, accepted)
    line_site = f"{site}/verifier/events.jsonl"
    expected = [(seq, t, at) for seq, t, at in zip(seqs, times, (0.0, 2.0, 2.0, 2.0), strict=True)]
    last = events[-1]
    faults = [("clock-beyond", {**last, "t": beyond}, f"t {beyond} is more than 0.5 s below an earlier t {high}"),
              ("seq-duplicate", {**last, "seq": seqs[-2]}, f"seq {seqs[-2]} is not above"),
              ("seq-regression", {**last, "seq": seqs[0] - 1}, f"seq {seqs[0] - 1} is not above")]
    for field, name, value in (("seq", "float", float(seqs[-1])), ("seq", "string", str(seqs[-1])),
                               ("seq", "bool", True), ("t", "nan", math.nan), ("t", "inf", math.inf),
                               ("t", "negative-inf", -math.inf), ("t", "string", str(boundary)), ("t", "bool", False)):
        faults.append((f"{field}-{name}", {**last, field: value}, f"'{field}'"))
    for field in ("seq", "t", "seat", "kind", "method", "ok", "status"):
        faults.append((f"missing-{field}", {k: v for k, v in last.items() if k != field}, f"'{field}'"))
    for name, event, reason in faults:
        log.write_text(_log_text([*events[:-1], event]), encoding="utf-8")
        _input_case(sim, root, args, name, f"{line_site}:4: {reason}")
    lines = _log_text(events).splitlines(keepends=True)
    for name, text, number in (("malformed", lines[0] + "{not json\n" + "".join(lines[2:]), 2),
                               ("non-object", lines[0] + "[]\n" + "".join(lines[2:]), 2),
                               ("torn-final", "".join(lines)[:-2], 4)):
        log.write_text(text, encoding="utf-8")
        _input_case(sim, root, args, name, f"{line_site}:{number}: malformed event line")
    log.write_text("".join(lines)[:-1], encoding="utf-8")
    _input_case(sim, root, args, "complete-final-no-newline", expected)
    host = bare / "host.json"
    host_text = host.read_text(encoding="utf-8")
    host.write_text(json.dumps({**json.loads(host_text), "seats": []}), encoding="utf-8")
    _input_case(sim, root, args, "empty-seats", f"{site}/host.json: no 'seats' list")
    host.write_text(host_text, encoding="utf-8")
    for path, reason in ((host, "no host.json"), (log, "no event log")):
        target = path.with_name(path.name + ".target")
        path.rename(target)
        path.symlink_to(target.name)
        _input_case(sim, root, args, f"symlink-{path.name}", expected)
        path.unlink()
        path.symlink_to(target.name + ".absent")
        _input_case(sim, root, args, f"dangling-{path.name}", f"{site}: {reason}")
        path.unlink()
        target.rename(path)


def _scenario(sim: Measured, seed: int, root: Path) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    real, events = generate(seed)
    sim.require("timeline/generate", "same-seed-same-log", _log_text(generate(seed)[1]) == _log_text(events))
    directory = root / f"trial-{seed}"
    write_trial(directory, real, events, {"family": "toy", "condition": "c", "reward": 0.5})
    _check_events(sim, Random(seed), directory, events)
    _check_stale(sim, directory, real, events)
    return real, events


def _near(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return math.isclose(left, right, abs_tol=1e-5)


def _brute_group(items: list[tuple[float | None, list[dict[str, Any]]]]) -> dict[str, Any]:
    seats = [seat for _, rows in items for seat in rows]
    shares = [seat["acts_missed"] / seat["acts"] for seat in seats if seat["acts"]]
    maxima = [seat["read_age_max"] for seat in seats if seat["read_age_max"] is not None]
    rewards = [reward for reward, _ in items if reward is not None]
    return {"trials": len(items), "real_seats": len(seats), "acts": sum(seat["acts"] for seat in seats),
            "acts_missed": sum(seat["acts_missed"] for seat in seats),
            "missed_share_mean": statistics.fmean(shares) if shares else None,
            "read_age_max_median": statistics.median(maxima) if maxima else None,
            "longest_burst_mean": statistics.fmean([seat["longest_burst"] for seat in seats]),
            "reward_mean": statistics.fmean(rewards) if rewards else None, "no_reward": len(items) - len(rewards)}


def _cli_edges(sim: Measured, directory: Path, real: tuple[str, ...], events: list[dict[str, Any]]) -> None:
    step, path = "timeline/options", str(directory)
    status, raw, error = command(path, "--json")
    roles = [(row["seq"], row["role"]) for row in map(json.loads, raw.splitlines())]
    expected = [(e["seq"], "world" if e["seat"] is None else "real" if e["seat"] in real else "scripted")
                for e in events]
    sim.require(step, "interleaved-roles", (status, error, roles) == (0, "", expected), str(roles))
    status, wide, error = command(path, "--width", "1000000")
    lines = wide.splitlines()
    sim.require(step, "wide-retains-payload", status == 0 and not error and len(lines) == 1 + len(events)
                and all(line.endswith(json.dumps(e["response"])) for line, e in zip(lines[1:], events, strict=False)))
    if not lines:
        return
    narrow = [lines[0][:40], *(line[:39] + "~" for line in lines[1:])]
    sim.require(step, "minimum-width", command(path, "--width", "40") == (0, "\n".join(narrow) + "\n", ""))
    status, text, error = command(path, "--width", "39")
    sim.require(step, "below-minimum-width", status == 2 and not text and "--width" in error and "40" in error)
    backwards = ("--from", str(events[-1]["seq"]), "--to", str(events[0]["seq"]))
    for name, flags in (("backwards", backwards), ("absent-seat", ("--seat", "absent"))):
        sim.require(step, name + "-json", command(path, *flags, "--json") == (0, "", ""))
        sim.require(step, name + "-text", command(path, *flags) == (0, lines[0] + "\n", ""))
    status, raw, error = command(path, "--stale", "--seat", "absent", "--json")
    report = json.loads(raw) if status == 0 else {}
    sim.require(step, "absent-stale-seat", not error and report.get("acts") == [] and report.get("seats") == [])
    for name, flags, option in (("stale-range", backwards, "--from"),
                                ("summary-seat", ("--summary", "--seat", "absent"), "--seat")):
        status, text, error = command(path, "--stale", *flags)
        sim.require(step, name, status == 2 and not text and option in error)


def _edge_trial(sim: Measured, rng: Random, directory: Path) -> list[dict[str, Any]]:
    idle, worker, blind, scripted, unknown = rng.sample([f"p{n}" for n in range(9)], 5)
    real = (idle, worker, blind)
    schedule = ((idle, "GET", True), (worker, "GET", True), (blind, "POST", True), (scripted, "PUT", True),
                (unknown, "POST", False), (None, "DELETE", True), (worker, "POST", True), (worker, "GET", False),
                (blind, "POST", False), (worker, "POST", True))
    events = []
    seq = rng.randint(1, 30)
    for index, (seat, method, ok) in enumerate(schedule):
        seq += rng.randint(1, 3)
        events.append({"seq": seq, "t": _START + index / 4, "seat": seat, "method": method, "ok": ok,
                       "kind": _kind(rng, seat, method), "status": 200 if ok else 409,
                       "response": "x" * 256 + str(seq)})
    write_trial(directory, real, events, {"family": "edges"})
    _check_stale(sim, directory, real, events)
    _cli_edges(sim, directory, real, events)
    acts = brute_acts(events, real)
    return [brute_seat(events, seat, acts) for seat in real]


def _summary_tree(rng: Random, base: Path) -> dict[tuple[str, str, str], list]:
    expected: dict[tuple[str, str, str], list] = {}
    for number in range(rng.randint(2, 6)):
        real, events = generate(rng.getrandbits(32))
        key = (rng.choice(("depot", "dossier")), rng.choice(("a", "b")), rng.choice(("x", "y")))
        reward = rng.choice((None, 0.0, 0.25, 1.0))
        facts = {"family": key[0], "condition": key[1], "agent": {"name": key[2]}, "reward": reward}
        write_trial(base / key[2] / f"t{number:02d}", real, events, facts)
        acts = brute_acts(events, real)
        expected.setdefault(key, []).append((reward, [brute_seat(events, seat, acts) for seat in real]))
    write_trial(base / "_lost" / "t", ("p1",), [], {"family": "lost"})
    write_trial(base / "x" / "_incomplete" / "t", ("p1",), [], {"family": "incomplete"})
    for name in ("broken", "broken-z"):
        broken = base / "y" / name
        broken.mkdir(parents=True)
        (broken / "host.json").write_text(json.dumps({"family": "depot"}), encoding="utf-8")
    return expected


class _Scan(AbstractContextManager["_Scan"], Iterator[os.DirEntry[str]]):
    def __init__(self, entries: Iterator[os.DirEntry[str]]) -> None:
        self.entries = entries

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def close(self) -> None:
        self.entries = iter(())

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _summary_order(sim: Measured, base: Path, reverse: bool, text: str, raw: str) -> None:
    scan, iterdir = os.scandir, Path.iterdir
    seen: list[str] = []

    def visit(path: Path, entries: list[os.DirEntry[str]]) -> Iterator[os.DirEntry[str]]:
        for entry in entries:
            if path == base / "y" and entry.name in ("broken", "broken-z"):
                seen.append(entry.name)
            yield entry

    def scandir(path: Any = ".") -> Any:
        if isinstance(path, (str, Path)) and Path(path).is_relative_to(base):
            directory = Path(path)
            with scan(directory) as entries:
                return _Scan(visit(directory, sorted(entries, key=lambda entry: entry.name, reverse=reverse)))
        return scan(path)

    def paths(path: Path) -> Iterator[Path]:
        if not path.is_relative_to(base):
            yield from iterdir(path)
            return
        with scandir(path) as entries:
            for entry in entries:
                yield path / entry.name

    want = ["broken-z", "broken"] if reverse else ["broken", "broken-z"]
    with patch.object(os, "scandir", scandir), patch.object(Path, "iterdir", paths):
        for suffix, output in (((), text), (("--json",), raw)):
            seen.clear()
            got = command(str(base), "--stale", "--summary", *suffix)
            step = f"timeline/summary-order/{'desc' if reverse else 'asc'}/{'json' if suffix else 'text'}"
            sim.require(step, "enumeration", seen == want, f"{seen} != {want}")
            same = got == (0, output, "")
            detail = "" if same else f"expected={output!r}; got={got!r}".replace(str(base), "<root>")
            sim.require(step, "same-output", same, detail)


def _summary(sim: Measured, rng: Random, base: Path) -> None:
    expected = _summary_tree(rng, base)
    expected[("edges", "-", "-")] = [(None, _edge_trial(sim, rng, base / "edges"))]
    status, text, _ = command(str(base), "--stale", "--summary")
    status_json, raw, _ = command(str(base), "--stale", "--summary", "--json")
    sim.require("timeline/summary", "exit-0", status == 0 and status_json == 0)
    if status or status_json:
        return
    report = json.loads(raw)
    trials = sum(len(items) for items in expected.values())
    skipped = [item["trial"] for item in report["skipped"]]
    sim.require("timeline/summary", "walk", report["trials"] == trials + 2
                and skipped == [str(base / "y" / name) for name in ("broken", "broken-z")],
                str(skipped).replace(str(base), "<root>"))
    keys = [(row["family"], row["condition"], row["agent"]) for row in report["groups"]]
    sim.require("timeline/summary", "sorted-groups", keys == sorted(expected))
    for row in report["groups"]:
        want = _brute_group(expected.get((row["family"], row["condition"], row["agent"]), []))
        same = all(_near(row[name], value) for name, value in want.items())
        sim.require("timeline/summary", "group-recount", same, f"{row} != {want}")
    sim.require("timeline/summary", "sums", sum(row["trials"] for row in report["groups"]) == trials)
    sim.require("timeline/summary", "json-text-same", timeline_command.summary_text(report) == text)
    for reverse in (False, True):
        _summary_order(sim, base, reverse, text, raw)


def _fixture(sim: Measured, root: Path) -> None:
    events = []
    for index, token in enumerate(_STALE_T.split()):
        seat, code = (None if token.startswith("-") else token[:2]), token[-1]
        method, kind = {"o": ("POST", "open"), "m": ("POST", "msg"), "R": ("GET", "msgs"),
                        "C": ("POST", "admin.close")}[code]
        events.append({"seq": index + 1, "t": _START + index / 100, "seat": seat, "kind": kind, "method": method,
                       "ok": True, "status": 200, "request": None, "response": None})
    acts, _ = timeline.stale(timeline.order(events, "stale-t"), ("p2",))
    got = {row["seq"]: (row["read_seq"], row["missed"], row["burst"]) for row in acts}
    sim.require("timeline/stale-t", "hand-checked", got == _STALE_T_ACTS, str(got))
    sim.require("timeline/stale-t", "burst-of-7", {row["burst_len"] for row in acts if row["burst"]} == {7})
    kinds = [row["missed_kinds"] for row in acts if row["missed"]]
    sim.require("timeline/stale-t", "missed-kinds", kinds == [{"msg": 1, "open": 2}] * 5, str(kinds))
    _check_acts(sim, "timeline/stale-t", events, ("p2",), acts)
    write_trial(root / "stale-t", ("p2",), events, {})
    status, raw, _ = command(str(root / "stale-t"), "--stale", "--json")
    sim.require("timeline/stale-t", "command", status == 0 and json.loads(raw)["acts"] == acts)


def _covers(name: str, real: tuple[str, ...], events: list[dict[str, Any]]) -> bool:
    if name == "equal-times":
        return any(left["t"] == right["t"] for left, right in zip(events, events[1:], strict=False))
    assert name == "no-read-first-act"
    return any(row[0] is None for row in brute_acts(events, real).values())


def check(sim: Measured) -> None:
    with sim.measure("timeline"), TemporaryDirectory(prefix="muster-timeline-sim-") as folder:
        root = Path(os.path.realpath(folder))
        _scenario(sim, sim.seed, root)
        _broken(sim, root, Random(f"timeline/errors/{sim.seed}"))
        _summary(sim, Random(sim.seed ^ 0x7111), root / "runs")
        if sim.seed != 0:
            return
        _fixture(sim, root)
        for seed, name in _RECORDED:
            real, events = _scenario(sim, seed, root)
            sim.require("timeline/recorded", name, _covers(name, real, events), f"seed={seed}")
