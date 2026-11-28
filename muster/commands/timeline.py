from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from muster.render import number, table, to_json

DESCRIPTION = """Print the world events of a muster host trial in order, and how old each real seat's last read was when it acted.

DIR is a trial directory of `muster host`: host.json and verifier/events.jsonl (else artifacts/logs/world/events.jsonl).
Real seats are the seats of host.json; the other seats are scripted; an event with no seat is a world (admin) event.
Times are seconds since the first event. seq must increase strictly. An event time may be at most 0.5 s below the
latest earlier event time (wall clock steps); such an event takes that latest earlier time, so ages are never negative.

--stale prints 1 row for each act of a real seat, then 1 row for each real seat:
  read          an event of the seat with method GET and ok true (a refused GET is neither a read nor an act)
  act           an event of the seat with a method other than GET, also when it was refused
  read_age      seconds from the seat's latest earlier read to the act; - when the seat has no earlier read
  missed        acts of other seats (real or scripted) with a seq between that read and the act;
                world events do not count; - when the seat has no earlier read
  missed_kinds  the same count by kind
  burst         a maximal run of 2 or more acts of 1 seat with no read of that seat between them;
                shown as id/length
  seat row      reads, acts, acts with missed above 0, median and maximum read_age, bursts,
                the longest burst (0 when none), and the maximum missed inside a burst

--stale --summary: DIR is a root. Every directory with a host.json, except under _lost and _incomplete, is 1 trial.
1 row for each (family, condition, agent), sorted: trials, real seats, acts, acts with missed above 0, the mean over
real seats with acts of their share of acts with missed above 0, the median of the per-seat maximum read_age, the
mean longest burst over real seats, and the mean reward of host.json (trials with no reward are counted, not used).

Exit status: 0 done; 2 no host.json, no event log, a malformed event line, or options that do not go together."""

DEFAULT_WIDTH = 160
MIN_WIDTH = 40
EVENT_HEADERS = ("at", "seq", "seat", "role", "kind", "method", "status", "request -> response")
ACT_HEADERS = ("seq", "at", "seat", "kind", "method", "status", "read_seq", "read_age", "missed",
               "missed_kinds", "burst")
SEAT_HEADERS = ("seat", "reads", "acts", "missed>0", "age_median", "age_max", "bursts", "longest",
                "burst_missed_max")
GROUP_HEADERS = ("family", "condition", "agent", "trials", "seats", "acts", "missed>0", "share_mean",
                 "age_max_median", "longest_mean", "reward_mean", "no_reward")


def _width(text: str) -> int:
    value = int(text)
    if value < MIN_WIDTH:
        raise argparse.ArgumentTypeError(f"must be {MIN_WIDTH} or more")
    return value


def configure(parser: argparse.ArgumentParser) -> None:
    add = parser.add_argument
    add("path", type=Path, metavar="DIR", help="a muster host trial directory (a root with --summary)")
    add("--seat", action="append", default=[], metavar="NAME", help="only this seat (repeatable)")
    add("--from", dest="first", type=int, metavar="SEQ", help="only events with seq SEQ or above")
    add("--to", dest="last", type=int, metavar="SEQ", help="only events with seq SEQ or below")
    add("--width", type=_width, default=DEFAULT_WIDTH, metavar="N",
        help=f"cut each event line to N characters (default: {DEFAULT_WIDTH})")
    add("--stale", action="store_true", help="the read age and missed acts of each act of a real seat")
    add("--summary", action="store_true",
        help="with --stale: 1 row for each family, condition and agent under DIR")
    add("--json", action="store_true", help="print JSON (1 object for each event without --stale)")


def _short(value: Any) -> str:
    if value is None:
        return "-"
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def _age(value: float | None) -> str:
    return "-" if value is None else f"{value:.3f}"


def event_line(row: dict[str, Any], width: int) -> str:
    assert width >= MIN_WIDTH
    seat = row["seat"] if row["seat"] is not None else "-"
    head = (f"{row['at']:>9.3f} {row['seq']:>6} {seat:<5} {row['role']:<8} {row['kind']:<12} "
            f"{row['method']:<6} {row['status']:>3} ")
    room = max(8, (width - len(head)) // 2)
    request = _short(row["request"])
    request = request if len(request) <= room else request[:room - 1] + "~"
    line = f"{head}{request} -> {_short(row['response'])}"
    return line if len(line) <= width else line[:width - 1] + "~"


def event_text(rows: list[dict[str, Any]], width: int) -> str:
    header = "       at    seq seat  role     kind         method status request -> response"
    return "\n".join([header[:width], *(event_line(row, width) for row in rows)]) + "\n"


def event_json(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n" for row in rows)


def act_cells(row: dict[str, Any]) -> list[str]:
    kinds = row["missed_kinds"]
    shown = "-" if kinds is None else (",".join(f"{kind}:{count}" for kind, count in kinds.items()) or "0")
    burst = "-" if row["burst"] is None else f"{row['burst']}/{row['burst_len']}"
    read_seq = "-" if row["read_seq"] is None else str(row["read_seq"])
    missed = "-" if row["missed"] is None else str(row["missed"])
    return [str(row["seq"]), f"{row['at']:.3f}", row["seat"], row["kind"], row["method"], str(row["status"]),
            read_seq, _age(row["read_age"]), missed, shown, burst]


def seat_cells(row: dict[str, Any]) -> list[str]:
    inside = "-" if row["burst_missed_max"] is None else str(row["burst_missed_max"])
    return [row["seat"], str(row["reads"]), str(row["acts"]), str(row["acts_missed"]),
            _age(row["read_age_median"]), _age(row["read_age_max"]), str(row["bursts"]),
            str(row["longest_burst"]), inside]


def stale_text(report: dict[str, Any]) -> str:
    lines = [f"trial: {report['trial']}", f"family: {report['family']}  condition: {report['condition']}  "
             f"real: {','.join(report['real'])}  scripted: {','.join(report['scripted']) or '-'}", ""]
    lines.append(table(ACT_HEADERS, [act_cells(row) for row in report["acts"]], right=(0, 1, 5, 6, 7, 8)))
    lines += ["", table(SEAT_HEADERS, [seat_cells(row) for row in report["seats"]], right=tuple(range(1, 9)))]
    return "\n".join(lines) + "\n"


def group_cells(row: dict[str, Any]) -> list[str]:
    return [row["family"], row["condition"], row["agent"], str(row["trials"]), str(row["real_seats"]),
            str(row["acts"]), str(row["acts_missed"]), number(row["missed_share_mean"]),
            _age(row["read_age_max_median"]), number(row["longest_burst_mean"]), number(row["reward_mean"]),
            str(row["no_reward"])]


def summary_text(report: dict[str, Any]) -> str:
    lines = [f"root: {report['root']}", f"trials: {report['trials']}  skipped: {len(report['skipped'])}", ""]
    lines.append(table(GROUP_HEADERS, [group_cells(row) for row in report["groups"]], right=tuple(range(3, 12))))
    lines += [f"skipped {row['trial']}: {row['reason']}" for row in report["skipped"]]
    return "\n".join(lines) + "\n"


def stale_report(trial: Any, seats: frozenset[str]) -> dict[str, Any]:
    from muster.lab import timeline

    acts, rows = timeline.stale(trial.events, trial.real)
    scripted = sorted({event["seat"] for event in trial.events
                       if event["seat"] is not None and event["seat"] not in trial.real})
    return {"trial": str(trial.directory), "family": trial.host.get("family"),
            "condition": trial.host.get("condition"), "real": list(trial.real), "scripted": scripted,
            "acts": [row for row in acts if not seats or row["seat"] in seats],
            "seats": [row for row in rows if not seats or row["seat"] in seats]}


def _check(args: argparse.Namespace) -> None:
    from muster.lab.timeline import TimelineError

    if args.summary and not args.stale:
        raise TimelineError("--summary needs --stale")
    if args.stale and (args.first is not None or args.last is not None):
        raise TimelineError("--from and --to do not go with --stale")
    if args.summary and args.seat:
        raise TimelineError("--seat does not go with --summary")


def output(args: argparse.Namespace) -> str:
    from muster.lab import timeline

    _check(args)
    if args.summary:
        report = timeline.summary(args.path)
        return to_json(report) if args.json else summary_text(report)
    trial = timeline.load_trial(args.path)
    seats = frozenset(args.seat)
    if args.stale:
        report = stale_report(trial, seats)
        return to_json(report) if args.json else stale_text(report)
    rows = timeline.event_rows(trial.events, trial.real, seats, args.first, args.last)
    return event_json(rows) if args.json else event_text(rows, args.width)


def run(args: argparse.Namespace) -> int:
    from muster.lab.timeline import TimelineError

    try:
        text = output(args)
    except TimelineError as error:
        print(f"muster: timeline: {' '.join(str(error).split())}", file=sys.stderr)
        return 2
    print(text, end="")
    return 0
