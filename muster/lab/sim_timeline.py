from __future__ import annotations

import io
import json
import math
import os
import statistics
from collections import Counter
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, Protocol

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
        status = cli.main(["timeline", *args])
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
        lengths = {row["burst_len"] for row in rows if row["seat"] == seat and row["burst"] is not None}
        sim.require(step, "burst-length", all(length >= 2 for length in lengths))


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


def _broken(sim: Measured, root: Path, real: tuple[str, ...], events: list[dict[str, Any]]) -> None:
    status, _, error = command(str(root / "absent"))
    sim.require("timeline/errors", "no-host-json", status == 2 and "no host.json" in error)
    bare = root / "bare"
    log = write_trial(bare, real, events, {})
    log.unlink()
    status, _, error = command(str(bare))
    sim.require("timeline/errors", "no-event-log", status == 2 and "no event log" in error)
    if len(events) < 2:
        return
    lines = _log_text(events).splitlines(keepends=True)
    changes = {"malformed": (1, "{not json\n"),
               "seq": (1, json.dumps({**events[1], "seq": events[0]["seq"]}) + "\n"),
               "time": (1, json.dumps({**events[1], "t": _clocks(events)[0] - 1.0}) + "\n")}
    for name, (index, line) in changes.items():
        log.write_text("".join([*lines[:index], line, *lines[index + 1:]]), encoding="utf-8")
        status, _, error = command(str(bare))
        sim.require("timeline/errors", f"{name}-line", status == 2 and f"{log}:{index + 1}:" in error, error)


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
    (base / "y" / "broken").mkdir(parents=True)
    (base / "y" / "broken" / "host.json").write_text(json.dumps({"family": "depot"}), encoding="utf-8")
    return expected


def _summary(sim: Measured, rng: Random, base: Path) -> None:
    expected = _summary_tree(rng, base)
    status, text, _ = command(str(base), "--stale", "--summary")
    status_json, raw, _ = command(str(base), "--stale", "--summary", "--json")
    sim.require("timeline/summary", "exit-0", status == 0 and status_json == 0)
    if status or status_json:
        return
    report = json.loads(raw)
    trials = sum(len(items) for items in expected.values())
    sim.require("timeline/summary", "walk", report["trials"] == trials + 1 and len(report["skipped"]) == 1
                and report["skipped"][0]["trial"].endswith("broken"), str(report["skipped"]))
    keys = [(row["family"], row["condition"], row["agent"]) for row in report["groups"]]
    sim.require("timeline/summary", "sorted-groups", keys == sorted(expected))
    for row in report["groups"]:
        want = _brute_group(expected.get((row["family"], row["condition"], row["agent"]), []))
        same = all(_near(row[name], value) for name, value in want.items())
        sim.require("timeline/summary", "group-recount", same, f"{row} != {want}")
    sim.require("timeline/summary", "sums", sum(row["trials"] for row in report["groups"]) == trials)
    sim.require("timeline/summary", "json-text-same", timeline_command.summary_text(report) == text)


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
        real, events = _scenario(sim, sim.seed, root)
        _broken(sim, root, real, events)
        _summary(sim, Random(sim.seed ^ 0x7111), root / "runs")
        if sim.seed != 0:
            return
        _fixture(sim, root)
        for seed, name in _RECORDED:
            real, events = _scenario(sim, seed, root)
            sim.require("timeline/recorded", name, _covers(name, real, events), f"seed={seed}")
