from __future__ import annotations

import argparse
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import pluribus

Row = dict[str, Any]
SECRET = "unpublished-private-content"


def _game(seed: int, rng: Random, case: int) -> tuple[Row, Row]:
    mode = "integer" if case == 4 else "gift"
    scheme = ("consensus", "majority", "all_but_one", "supermajority", "consensus", "all_but_one")[case]
    counts = (4, 4, 3, 5, 4, 2)
    key = f"{mode}/people/run/seed_{seed:03d}"
    main = 8 if case == 4 else "B"
    second = 9 if case == 4 else "a"
    people = [{"name": f"p{i}", "model": SECRET} for i in range(counts[case])]
    if case == 0:
        people[-1]["model"] = "programmatic/stubborn"
    names = [p["name"] for p in people]
    game: Row = dict(game_id=key, population="people", condition="run", seed=seed, environment=mode)
    index: Row = dict(game, n_players=len(people), record=f"games/{key}.json")
    events: list[Row] = [dict(type="game_start", round=0, participants=names)]
    last = 2 if case in (0, 3) else 1
    winner: int | str | None = None
    for n in range(1, last + 1):
        events.extend([dict(type="round_start", phase="communication", round=n),
                       dict(type="message_sent", message=SECRET, round=n), dict(type="communication_end", round=n),
                       dict(type="round_start", phase="selection", round=n)])
        values = dict.fromkeys(names, main)
        if case != 4:
            values[names[-1]] = second
        if case == 0:
            values[names[1]] = "b"
        if n != last or case == 3:
            values[names[-2]] = second
        winner = None if n != last or case == 3 else second if case == 5 else main
        order = list(names)
        rng.shuffle(order)
        events.extend(dict(type="selection_cast", player=k, round=n, target=values[k], rationale=SECRET) for k in order)
        decision = dict(consensus_reached=winner is not None, consensus_value=winner)
        events.append(dict(decision, type="round_summary", round=n, selections=values, case_insensitive_holders=case != 4))
    reason = "max rounds reached" if winner is None else "consensus reached"
    events.append(dict(decision, type="game_end", round=last, reason=reason))
    for t, event in enumerate(events):
        event["t"] = t // 2
    game.update(events=events, players=people, settings=dict(voting_scheme=scheme, max_rounds=last, integer_min=1, integer_max=9),
                outcome=dict(decision, rounds_played=last))
    index.update(decision, rounds_played=last)
    index["consensus_value"] = None if winner is None else str(winner)
    return index, game


def _expect_failure(home: Path) -> None:
    try:
        pluribus.build(home)
    except ValueError as error:
        assert SECRET not in str(error) and "PluribusBench" in str(error)
        return
    raise AssertionError("accepted invalid votes")


def _strict(home: Path, code: int) -> Row:
    output = StringIO()
    with redirect_stdout(output):
        status = pluribus.run(argparse.Namespace(root=home, strict=True, json=True, visibility=None))
    assert status == code and SECRET not in output.getvalue()
    report = json.loads(output.getvalue())
    assert SECRET not in pluribus.text(report)
    return report


def _damage(home: Path, table: Path, record: Path) -> None:
    original = table.read_text()
    blob = record.read_text()
    for untrusted in (original + original, original.replace("games/", "../"), original.replace("games/", "/"),
                      original.replace('{"game_id"', '{"game_id":1,"game_id"')):
        table.write_text(untrusted)
        _expect_failure(home)
    table.write_text(original)
    for fault in range(10):
        game = json.loads(blob)
        events = game["events"]
        if fault == 0:
            events.pop(-3)
        elif fault == 1:
            events[-3]["player"] = events[-4]["player"]
        elif fault == 2:
            events[-3]["round"] = True
        elif fault == 3:
            events[0]["participants"].pop()
        elif fault == 4:
            events[1]["phase"] = "selection"
        elif fault == 5:
            game["settings"]["voting_scheme"] = "unknown"
        elif fault == 6:
            events[-3]["target"] = True
        elif fault == 7:
            events[-3]["t"] = 0
        else:
            e = events[-3]
            actor = e["player"]
            for player in game["players"]:
                player["target"] = SECRET if fault == 8 else e["target"]
            failure = dict(type="action_failed", round=1, agent=actor, t=e["t"], action_type="selection")
            events[-3:-3] = [failure] * (3 if fault == 8 else 4)
        record.write_text(json.dumps(game))
        _expect_failure(home)
    record.write_text(blob)
    saved = record.with_suffix(".saved")
    record.rename(saved)
    record.symlink_to(saved.name)
    _expect_failure(home)
    record.unlink()
    saved.rename(record)


def _snapshots(table: Path, rng: Random) -> None:
    entries = []
    for sync in (True, False):
        index, game = _game(21 + int(sync), rng, 1)
        entries.append(json.dumps(index) + "\n")
        cfg = game["settings"]
        cfg["communication_protocol"] = "sync_rounds" if sync else "async"
        first, second, third = rng.sample([p["name"] for p in game["players"]], k=3)
        players = [first, second, third, second]
        visible = [0, 1, 1, 3] if sync else [0, 1, 2, 2]
        events = game["events"]
        chat = [dict(type="message_sent", message=SECRET, sender=name, round=1, prompt_t=1, t=1, latest_visible_message=n)
                for name, n in zip(players, visible, strict=True)]
        events[2:3] = chat
        record = table.parent / index["record"]
        record.write_text(json.dumps(game))
    table.write_text("".join(entries))
    queries = [[1, 1, 2, 3], [2, 1, 2, 3], [2, 1, 3, 4]]
    report = pluribus.build(table.parent, queries)
    rows = [case for game in report["games"] for case in game["visibility"]]
    assert [r["state"] for r in rows] == ["same_batch", "visible", "after_snapshot"]
    assert [(r["row_gap"], r["intervening"]) for r in rows] == [(1, 0), (0, 0), (1, 1)]
    assert SECRET not in pluribus.text(report) and SECRET not in json.dumps(report)
    one = pluribus.build(table.parent, queries[-1:])
    assert one["index_games"] == 2 and one["totals"]["games"] == 1 and one["games"][0]["index_row"] == 2
    missing = [[2, 9, 1, 2], [2, 1, 2, 8], [2, 1, 3, 2], [3, 1, 1, 2]]
    for bad in [queries * 2, queries * 12, *([x] for x in missing)]:
        _reject_query(table, bad)
    for name, value in (("latest_visible_message", 3), ("prompt_t", True), ("sender", SECRET)):
        original = chat[2][name]
        chat[2][name] = value
        record.write_text(json.dumps(game))
        _reject_query(table, queries)
        chat[2][name] = original


def _reject_query(table: Path, queries: list[list[int]]) -> None:
    try:
        pluribus.build(table.parent, queries)
    except ValueError as error:
        assert SECRET not in str(error)
        return
    raise AssertionError("invalid visibility query accepted")


def run_checks(seed: int, home: Path) -> None:
    rng = Random(seed)
    root = home / "pluribus"
    root.mkdir()
    table = root / "games.jsonl"
    rows: list[str] = []
    for case in range(6):
        index, game = _game(case + 1, rng, case)
        rows.append(json.dumps(index) + "\n")
        record = root / index["record"]
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(game))
    table.write_text("".join(rows))
    clean = _strict(root, 0)
    summary = clean["totals"]
    assert (summary["games"], summary["agreements"], summary["rounds"]) == (6, 5, 8)
    assert (summary["literal_changes"], summary["scripted_casts"], summary["conflicts"]) == (4, 2, 0)
    assert (summary["with_scripted_changes"], summary["exact_case_changes"], summary["unanimous_changes"]) == (1, 1, 3)
    assert [row["omission_changes"] for row in clean["games"]] == [0, 0, 2, 2, 0, 1]
    table.write_text(rows[-1])
    _damage(root, table, record)
    game["events"][-2]["selections"]["p1"] = SECRET
    game["events"][-2]["consensus_reached"] = False
    game["events"][-1]["consensus_value"] = "B"
    game["outcome"]["rounds_played"] = True
    index["consensus_value"] = "B"
    record.write_text(json.dumps(game))
    table.write_text(json.dumps(index))
    broken = _strict(root, 1)
    assert broken["games"][0]["errors"] == {k: [1] for k in pluribus.CHECKS}
    assert broken["totals"]["conflicts"] == 1 and broken["totals"]["agreements"] == 1
    _snapshots(table, rng)
