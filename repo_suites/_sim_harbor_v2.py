from __future__ import annotations

import json
from pathlib import Path
from random import Random
from typing import Any

from . import harbor_export, rt_common, rt_coord

SEEDS = (26121911, 26121912, 26121913)
PRIVATE = "private-never-export"
Row = dict[str, Any]


def _hub(rng: Random) -> tuple[list[Row], Row]:
    seats = [f"{PRIVATE}-{i}" for i in range(3)]
    rng.shuffle(seats)
    first, second, third = seats
    start = dict(seats=seats, task=PRIVATE, mode="team")
    clock = rng.randint(100, 10000)
    hub = rt_coord.Coord(start)
    rows = [rt_common.make_row(rt_common.GENESIS, 1, clock, "world_started", None, start)]
    for source, target in ((first, "*"), (third, second), (first, second), (second, None)):
        if target:
            status, _, events = hub.send(source, dict(to=target, text=PRIVATE))
        else:
            status, _, events = hub.receive(source)
        assert status == 200
        for kind, data in events:
            clock += rng.randint(0, 3)
            rows.append(rt_common.make_row(rows[-1]["entry_hash"], len(rows) + 1, clock, kind, source, data))
            hub.apply(rows[-1])
    for kind, seat in (("push", second), ("denied", third), ("world_closed", None)):
        rows.append(rt_common.make_row(rows[-1]["entry_hash"], len(rows) + 1, clock, kind, seat, {"refs": PRIVATE}))
    stats = {s: dict(exit_code=0, model=PRIVATE, tokens_in=42) for s in seats}
    stats[third].update(timed_out=True, exit_code=-9)
    report = dict(task=PRIVATE, seats=stats, mode="team", reward=1, label=PRIVATE, run_id=PRIVATE)
    return rows, report


def _write(run: Path, rows: list[Row], report: Row, corrupt: bool = False) -> None:
    run.mkdir(parents=True, exist_ok=True)
    head = rt_common.GENESIS
    lines = []
    for seq, row in enumerate(rows, 1):
        saved = rt_common.make_row(head, seq, row["ts"], row["kind"], row["seat"], row["data"])
        head = saved["entry_hash"]
        lines.append(rt_common.canon(saved))
    if corrupt:
        lines[-1] = lines[-1].replace(head, rt_common.GENESIS)
    (run / "summary.json").write_text(rt_common.canon(dict(report, wal_head=head)), encoding="utf-8")
    (run / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for seat in report["seats"]:
        (run / f"{seat}.stdout.log").write_text(PRIVATE, encoding="utf-8")


def _check_trial(trial: Path, info: Row) -> None:
    assert info["messages_sent"] == 4 and info["messages_received"] == 3 and info["events_exported"] == 6
    result = json.loads((trial / "result.json").read_bytes())
    assert result["reward_valid"] and result["verifier_result"]["rewards"]["reward"] == 1
    assert PRIVATE not in rt_common.canon([result, info])
    names = [row["seat"] for row in result["seat_results"]]
    assert names == ["seat-1", "seat-2", "seat-3"]
    ids = [f"{trial.name}:{name}" for name in names]
    for index, seat in enumerate(names):
        log = (trial / "seats" / seat / "agent/trajectory.atif.jsonl").read_bytes()
        assert PRIVATE.encode() not in log and str(trial).encode() not in log
        meta, node, *steps = map(json.loads, log.splitlines())
        assert meta["meta"]["schema_version"] == "ATIF-v2.0" and "coordination-only" in rt_common.canon(meta)
        assert node["trajectory_id"] == ids[index] and "parent_trajectory_id" not in node["trajectory"]
        assert node["trajectory"]["status"] == ("failed" if index == 2 else "completed")
        for n, row in enumerate(steps, 1):
            step = row["step"]
            assert row["trajectory_id"] == ids[index] and step["step_id"] == n
            assert set(step) == {"step_id", "source", "content", "actions"} and step["source"] == "agent"
            action, = step["actions"]
            assert action["type"] == "internal" and set(action) <= {"action_id", "type", "name", "canonical"}
        if index == 1:
            read = steps[0]["step"]["actions"][0]["canonical"]["multi"]["actions"]
            parts = [item["message_read"] for item in read]
            assert [item["message_ids"] for item in parts] == [["m1"], ["m3"], ["m4"]]
            assert [item["senders"][0]["trajectory_id"] for item in parts] == [ids[0], ids[2], ids[0]]


def _faults(root: Path, rng: Random) -> None:
    faults = ["incomplete", "repeated", "actor", "target", "sequence", "chain", "roster", "model", "open", "duplicate"]
    rng.shuffle(faults)
    for fault in faults:
        rows, report = _hub(rng)
        recv = next(row for row in rows if row["kind"] == "recv")
        if fault == "incomplete":
            recv["data"]["ids"].pop()
        if fault == "repeated":
            recv["data"]["ids"].append("m1")
        if fault == "actor":
            recv["seat"] = rows[1]["seat"]
        if fault == "target":
            rows[1]["data"]["to"] = rows[1]["seat"]
        if fault == "sequence":
            rows[2]["data"]["id"] = "m1"
        if fault == "roster":
            report["seats"].pop(rows[1]["seat"])
        if fault == "model":
            report["seat_models"] = {"extra": PRIVATE}
        if fault == "open":
            rows.pop()
        source = root / "native"
        if fault == "duplicate":
            rows, report = _hub(Random(7))
        _write(source / "z", rows, report, fault == "chain")
        out = root / fault
        try:
            harbor_export.export_target(source, out, atif_v2=True)
        except ValueError:
            assert not out.exists() or not any(out.iterdir())
        else:
            raise AssertionError(fault)
        mismatch = fault in ("roster", "model")
        try:
            info = harbor_export.export_target(source, out, atif_v2=True, skip_roster_mismatch=True)
        except ValueError:
            assert not mismatch and not any(out.iterdir())
        else:
            assert mismatch and info["selected"] == 2 and info["trial_count"] == 1
            assert sum(info["skipped"].values()) == 1 and "Skipped 1" in harbor_export.format_export_md(info)
            assert PRIVATE not in rt_common.canon(info)


def run_checks(root: Path) -> None:
    for seed in SEEDS:
        home = root / str(seed)
        run, out = home / "native/a", home / "out"
        _write(run, *_hub(Random(7)))
        info = harbor_export.export_run(run, out, atif_v2=True)
        assert info == harbor_export.export_run(run, out, atif_v2=True)
        trial = out / info["trial_name"]
        _check_trial(trial, info)
        _faults(home, Random(seed))
        (trial / "extra").symlink_to(run / "summary.json")
        try:
            harbor_export.export_run(run, out, atif_v2=True)
        except FileExistsError:
            assert (trial / "extra").is_symlink()
        else:
            raise AssertionError("accepted a changed export")
