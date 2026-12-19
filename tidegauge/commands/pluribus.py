from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from tidegauge import pluribus_visibility as visibility
from tidegauge import render

HELP = "recount PluribusBench votes and check reported agreements"
DESCRIPTION = (
    "Read games.jsonl and its game records, including each selection phase.\n"
    "Compare the published rule with literal unanimity and single-voter omissions on the final ballot.\n"
    "Show index rows and file hashes without disclosing names, votes, messages or paths."
)
LIMIT = (
    "Each omission recomputes the threshold for the remaining voters on the recorded final ballot. "
    "This cannot predict how a smaller group would negotiate or verify individual rewards."
)
SCHEMES = ("consensus", "all_but_one", "supermajority", "majority")
MODES = ("integer", "code", "gift", "meeting", "meeting_two_day", "coordinate", "reservation")
CHECKS = ("selections", "round_summary", "game_end", "outcome", "index")
FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
MAX_GAMES, MAX_TOTAL, MAX_RECORD = 8192, 1 << 30, 4 << 20
Row = dict[str, Any]
Vote = int | str
Votes = dict[str, Vote]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("root", type=Path, metavar="DATASET", help="directory containing games.jsonl and games/")
    parser.add_argument("--visibility", type=int, action="append", nargs=4, metavar=("ROW", "ROUND", "EARLIER", "LATER"),
                        help="read only selected games and check a message pair, all positions start at 1 (repeat up to 32)")
    parser.add_argument("--json", action="store_true", help="include per-game evidence and input digests")
    parser.add_argument("--strict", action="store_true", help="exit 1 on disagreement with a reported result")


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("invalid PluribusBench evidence")


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    result = dict(pairs)
    _need(len(result) == len(pairs))
    return result


def _constant(_: str) -> None:
    raise ValueError("invalid number")


def _parse(raw: bytes) -> Row:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant)
    _need(isinstance(obj, dict))
    return obj


def _read(root: int, parts: list[str], budget: list[int]) -> tuple[bytes, str]:
    assert len(parts) in (1, 5) and budget[0] >= 0
    with ExitStack() as stack:
        fd = root
        for name in parts[:-1]:
            fd = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
        with os.fdopen(os.open(parts[-1], FLAGS, dir_fd=fd), "rb") as handle:
            info = os.fstat(handle.fileno())
            _need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= min(MAX_RECORD, budget[0]))
            raw = handle.read(info.st_size + 1)
            _need(len(raw) == info.st_size)
    budget[0] -= len(raw)
    return raw, hashlib.sha256(raw).hexdigest()


def _identity(row: Row) -> str:
    parts = [row[k] for k in ("environment", "population", "condition")]
    _need(all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", p) for p in parts))
    _need(parts[0] in MODES and type(row["seed"]) is int and 0 <= row["seed"] <= 99999999)
    key = "/".join([*parts, f"seed_{row['seed']:03d}"])
    _need(row["game_id"] == key)
    return key


def _roster(game: Row, index: Row) -> set[str]:
    players = game["players"]
    _need(type(index["n_players"]) is int and isinstance(players, list))
    _need(2 <= len(players) == index["n_players"] <= 64)
    _need(all(isinstance(p[k], str) and 0 < len(p[k].strip()) <= 512 for p in players for k in ("name", "model")))
    people = {p["name"] for p in players}
    _need(len(people) == len(players))
    return people


def _same(a: object, b: object) -> bool:
    return type(a) is type(b) and a == b


def _agrees(row: Row, value: Vote | None) -> bool:
    return row["consensus_reached"] is (value is not None) and _same(row["consensus_value"], value)


def _threshold(scheme: str, n: int) -> int:
    assert scheme in SCHEMES and 1 <= n <= 64
    return (n, max(1, n - 1), n - n // 4, n // 2 + 1)[SCHEMES.index(scheme)]


def _key(value: Vote, fold: bool) -> str:
    return str(value).lower() if fold else str(value)


def _tally(votes: Votes, scheme: str, fold: bool) -> tuple[Vote | None, int]:
    groups = {name: _key(v, fold) for name, v in votes.items()}
    count = Counter(groups.values())
    leader = min(count, key=lambda key: (-count[key], key))
    size = count[leader]
    if size < _threshold(scheme, len(votes)):
        return None, size
    voter = min(name for name, key in groups.items() if key == leader)
    return votes[voter], size


def _omissions(votes: Votes, scheme: str, fold: bool, winner: Vote | None) -> int:
    baseline = None if winner is None else _key(winner, fold)
    changes = 0
    for who in votes:
        smaller = {name: v for name, v in votes.items() if name != who}
        choice, _ = _tally(smaller, scheme, fold)
        changes += baseline != (None if choice is None else _key(choice, fold))
    assert 0 <= changes <= len(votes)
    return changes


def _last(ballots: Votes, votes: Votes, scheme: str, fold: bool, winner: Vote | None, size: int) -> Row:
    agreed = winner is not None
    literal = len(set(ballots.values())) == 1
    return dict(agreed=agreed, voting_scheme=scheme, eligible=len(votes), scripted=len(ballots) - len(votes),
                threshold=_threshold(scheme, len(votes)), support=size, literal=literal,
                with_scripted=_tally(ballots, scheme, fold)[0] is not None,
                exact_case=_tally(votes, scheme, False)[0] is not None,
                unanimous=size == len(votes), omission_changes=_omissions(votes, scheme, fold, winner))


def _recorded(events: list[Row]) -> Iterator[tuple[Row, str]]:
    previous = 0
    for event in events:
        _need(type(event["t"]) is int and event["t"] >= previous)
        previous = event["t"]
        yield event, _phase(event)


def _failure(row: Row, phase: str, people: set[str], ballots: Votes, failures: Counter[str]) -> None:
    actor = row["agent"]
    _need(actor in people and phase in ("vote", "chat"))
    if phase == "chat":
        _need(row["action_type"] == "communication")
    else:
        _need(row["action_type"] == "selection" and actor not in ballots)
        failures[actor] += 1
        _need(failures[actor] <= 3)


def _vote(row: Row, people: set[str], ballots: Votes, game: Row, failures: Counter[str]) -> None:
    actor, value = row["player"], row["target"]
    _need(actor in people and actor not in ballots)
    if failures[actor] == 3:
        player = next(p for p in game["players"] if p["name"] == actor)
        _need(_same(value, player["target"]))
    if game["environment"] == "integer":
        cfg = game["settings"]
        low, high = cfg["integer_min"], cfg["integer_max"]
        _need(type(value) is int and type(low) is int and type(high) is int and low <= value <= high)
    else:
        _need(isinstance(value, str) and 0 < len(value.strip()) <= 4096)
    ballots[actor] = value


def _phase(row: Row) -> str:
    kind = row["type"]
    if kind == "round_start":
        _need(row["phase"] in ("communication", "selection"))
        return str(row["phase"])
    _need(kind in ("message_sent", "player_wait", "player_end_communication", "communication_end",
                   "action_failed", "selection_cast", "round_summary", "game_start", "game_end"))
    return str(kind)


def _replay(game: Row, index: Row, people: set[str]) -> Row:
    cfg, mode, events = game["settings"], game["environment"], game["events"]
    scheme, limit = cfg["voting_scheme"], cfg["max_rounds"]
    _need(type(limit) is int and 1 <= limit <= 16 and scheme in SCHEMES)
    _need(isinstance(events, list) and 0 < len(events) <= 50000)
    fold = mode in ("gift", "code")
    counted = {p["name"] for p in game["players"] if not p["model"].startswith("programmatic/")}
    _need(len(counted) >= 2)
    errors: dict[str, list[int]] = {name: [] for name in CHECKS}
    number, phase = 0, "start"
    winner: Vote | None = None
    last: Row = {}
    ballots: Votes = {}
    failures: Counter[str] = Counter()
    fallbacks = 0
    for row, kind in _recorded(events):
        if kind == "communication":
            _need(phase == "ready" and number < limit)
            number, phase, ballots = number + 1, "chat", {}
            failures.clear()
        elif kind == "game_start":
            _need(phase == "start" and isinstance(row["participants"], list))
            _need(len(row["participants"]) == len(people) and set(row["participants"]) == people)
            phase = "ready"
        elif kind == "communication_end":
            _need(phase == "chat")
            phase = "waiting"
        elif kind == "selection":
            _need(phase == "waiting")
            phase = "vote"
        elif kind == "selection_cast":
            _need(phase == "vote")
            _vote(row, people, ballots, game, failures)
            fallbacks += failures[row["player"]] == 3
        elif kind == "action_failed":
            _failure(row, phase, people, ballots, failures)
        elif kind == "round_summary":
            _need(phase == "vote" and ballots.keys() == people)
            votes = {p: ballots[p] for p in counted}
            winner, size = _tally(votes, scheme, fold)
            summary = row["selections"]
            if not isinstance(summary, dict) or summary.keys() != people or any(
                not _same(summary[p], v) for p, v in ballots.items()
            ):
                errors["selections"].append(number)
            if not _agrees(row, winner) or row["case_insensitive_holders"] is not fold:
                errors["round_summary"].append(number)
            phase = "finish" if winner is not None or number == limit else "ready"
            if phase == "finish":
                last = _last(ballots, votes, scheme, fold, winner, size)
        elif kind == "game_end":
            _need(phase == "finish" and last)
            reason = "max rounds reached" if winner is None else "consensus reached"
            if not _agrees(row, winner) or row["reason"] != reason:
                errors["game_end"].append(number)
            phase = "done"
        else:
            _need(phase == "chat")
        _need(_same(row["round"], number))
    _need(phase == "done")
    for name, result in (("outcome", game["outcome"]), ("index", index)):
        value = str(winner) if name == "index" and winner is not None else winner
        if not _agrees(result, value) or not _same(result["rounds_played"], number):
            errors[name].append(number)
    return dict(**last, rounds=number, fallback_casts=fallbacks, errors={k: v for k, v in errors.items() if v})


def _game(fd: int, raw: bytes, seen: set[str], budget: list[int],
          selected: dict[int, list[visibility.Query]]) -> Row | None:
    index = _parse(raw)
    key = _identity(index)
    name = f"games/{key}.json"
    _need(key not in seen and index["record"] == name)
    seen.add(key)
    if selected and len(seen) not in selected:
        return None
    body, digest = _read(fd, name.split("/"), budget)
    game = _parse(body)
    _need(_identity(game) == key)
    row = _replay(game, index, _roster(game, index))
    if selected:
        row["visibility"] = visibility.trace(game, selected[len(seen)])
    return dict(index_row=len(seen), sha256=digest, **row)


def _totals(rows: list[Row]) -> Row:
    result = dict(games=len(rows), rounds=sum(r["rounds"] for r in rows),
                  fallback_casts=sum(r["fallback_casts"] for r in rows),
                  counted_casts=sum(r["rounds"] * r["eligible"] for r in rows),
                  scripted_casts=sum(r["rounds"] * r["scripted"] for r in rows),
                  agreements=sum(r["agreed"] for r in rows), conflicts=sum(bool(r["errors"]) for r in rows),
                  omissions=sum(r["omission_changes"] > 0 for r in rows),
                  omissions_at_least_two_left=sum(r["eligible"] >= 3 and r["omission_changes"] > 0 for r in rows))
    for name in ("literal", "with_scripted", "exact_case", "unanimous"):
        result[name + "_changes"] = sum(r[name] != r["agreed"] for r in rows)
    assert result["conflicts"] <= result["games"] <= result["rounds"]
    return result


def build(root: Path, queries: list[list[int]] | None = None) -> Row:
    rows: list[Row] = []
    seen: set[str] = set()
    budget = [MAX_TOTAL]
    where = "index"
    try:
        fd = os.open(root, FLAGS | os.O_DIRECTORY)
        try:
            data, digest = _read(fd, ["games.jsonl"], budget)
            _need(data.count(b"\n") <= MAX_GAMES)
            lines = data.removesuffix(b"\n").split(b"\n")
            _need(0 < len(lines) <= MAX_GAMES)
            selected = visibility.requests(queries, len(lines))
            for i, line in enumerate(lines, 1):
                where = f"index row {i}"
                row = _game(fd, line, seen, budget, selected)
                if row is not None:
                    rows.append(row)
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        raise ValueError(f"PluribusBench {where} missing, repeated, malformed or over the input limit") from None
    assert len(rows) == (len(selected) or len(seen))
    scope = {} if not selected else dict(index_games=len(seen), selected_only=True, visibility_limit=visibility.LIMIT)
    return dict(schema="tidegauge.pluribus.v1", index_sha256=digest, totals=_totals(rows), **scope,
                by_rule={s: _totals([r for r in rows if r["voting_scheme"] == s]) for s in SCHEMES},
                games=rows, limitation=LIMIT)


def text(report: Row) -> str:
    if report.get("selected_only"):
        items = [v for row in report["games"] for v in row["visibility"]]
        heading = f"Selected games only. {report['totals']['conflicts']} games have conflicting vote evidence."
        return heading + "\n\n" + visibility.text(items)
    fields = ("games", "agreements", "conflicts", "literal_changes", "omissions")
    records = [("Total", report["totals"]), *report["by_rule"].items()]
    rows = [[label, *(r[name] for name in fields)] for label, r in records if r["games"]]
    table = render.table(["Rule", "Games", "Agreed", "Conflicts", "Literal flips", "Omit-one flips"],
                         rows, right=(1, 2, 3, 4, 5))
    n = report["totals"]["omissions_at_least_two_left"]
    return "\n".join([table, "", "Literal requires identical votes from every seat, including scripted seats.",
                      f"At least one omission changes the decision in {n} games with at least 2 voters left.",
                      "Each column counts games. Only the literal check compares codes and gifts with case.", LIMIT])


def run(args: argparse.Namespace) -> int:
    report = build(args.root, args.visibility)
    print(render.to_json(report) if args.json else text(report))
    return int(args.strict and report["totals"]["conflicts"] > 0)
