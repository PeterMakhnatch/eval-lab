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


def _team_report(rng: Random, kind: str) -> tuple[list[Row], Row]:
    rows, report = _hub(rng)
    writers = list(report["seats"])
    report.update(orchestration_mode="team-falsify", seat_models=dict.fromkeys([*writers, "falsifier"], PRIVATE))
    if kind == "absent":
        report.update(error=PRIVATE, reward=None)
        return rows, report
    report["seats"]["falsifier"] = dict(exit_code=0, timed_out=kind == "timeout", model=PRIVATE)
    if kind in ("timeout", "one"):
        return rows, report
    for i, name in enumerate(writers):
        report["seats"][name + "_pass2"] = dict(exit_code=1 if i == 2 else 0, timed_out=i == 1)
    return rows, report


def _review_cases(root: Path, rng: Random) -> None:
    scenarios = ["absent", "timeout", "one", "two"]
    rng.shuffle(scenarios)
    for kind in scenarios:
        base, out = root / kind / "source", root / kind / "dest"
        rows, report = _team_report(rng, kind)
        _write(base, rows, report)
        try:
            harbor_export.export_target(base, out, atif_v2=True)
        except ValueError:
            assert not any(out.iterdir())
        else:
            raise AssertionError("silently narrowed a roster")
        info = harbor_export.export_target(base, out, atif_v2=True, include_team_falsify=True)
        assert "Team-falsify runs 1" in harbor_export.format_export_md(info)
        trial, = info["trials"]
        folder = out / trial["trial_name"]
        result = json.loads((folder / "result.json").read_bytes())
        assert result["reward_valid"] is (kind != "absent")
        review = result["team_falsify"]
        assert review == trial["team_falsify"] and PRIVATE not in rt_common.canon([info, result])
        expected = {"absent": "not_recorded", "timeout": "timed_out"}.get(kind, "completed")
        assert review["falsifier"] == expected
        again = dict(zip(("seat-1", "seat-2", "seat-3"), ("completed", "timed_out", "failed"), strict=True))
        assert review["second_pass"] == (again if kind == "two" else {})
        assert sorted(item.name for item in (folder / "seats").iterdir()) == sorted(again)
        for i, seat in enumerate(again):
            trace = folder / "seats" / seat / "agent/trajectory.atif.jsonl"
            meta, node, *_ = map(json.loads, trace.read_bytes().splitlines())
            assert "Team-falsify writers" in rt_common.canon(meta)
            failed = i == 2 or kind == "two" and i == 1
            assert ("exception_info" in result["seat_results"][i]) is failed
            assert (node["trajectory"]["status"] == "failed") is failed


def _review_faults(root: Path, rng: Random) -> None:
    faults = ["partial", "missing", "extra", "model", "collision", "without_review", "type", "wrong_mode", "outcome"]
    rng.shuffle(faults)
    for fault in faults:
        rows, report = _team_report(rng, "two")
        writers = rows[0]["data"]["seats"]
        stats = report["seats"]
        if fault == "partial":
            stats.pop(writers[0] + "_pass2")
        if fault == "missing":
            stats.pop(writers[1])
        if fault == "extra":
            stats["extra"] = {}
        if fault == "model":
            report["seat_models"]["extra"] = PRIVATE
        if fault == "collision":
            writers.append("falsifier")
        if fault == "without_review":
            stats.pop("falsifier")
        if fault == "type":
            stats["falsifier"]["exit_code"] = False
        if fault == "wrong_mode":
            report["orchestration_mode"] = "review-loop"
        if fault == "outcome":
            stats["falsifier"]["timed_out"] = True
        base, out = root / fault / "source", root / fault / "dest"
        _write(base, rows, report)
        try:
            harbor_export.export_target(base, out, atif_v2=True, include_team_falsify=True)
        except ValueError:
            assert not any(out.iterdir())
        else:
            raise AssertionError(fault)


def _reward_domain(root: Path, rng: Random) -> None:
    values = [-1, -rng.random(), -(1 << 52), 0, 0.0, rng.random(), 1, 1.0, None]
    rng.shuffle(values)
    for i, value in enumerate(values):
        rows, report = _hub(rng)
        report["reward"] = value
        run, out = root / str(i) / "run", root / str(i) / "out"
        _write(run, rows, report)
        original = (run / "summary.json").read_bytes()
        try:
            info = harbor_export.export_target(run, out, atif_v2=True, skip_roster_mismatch=True)
        except ValueError as error:
            assert value is not None and value < 0 and str(error) == "invalid saved reward"
            assert not any(out.iterdir())
        else:
            assert value is None or value >= 0
            trial, = info["trials"]
            result = json.loads((out / trial["trial_name"] / "result.json").read_bytes())
            assert result["verifier_result"]["rewards"]["reward"] == trial["reward"] == value
            assert result["reward_valid"] is trial["reward_valid"] is (value is not None)
        assert (run / "summary.json").read_bytes() == original


def _board(root: Path, rng: Random) -> None:
    cases = ["normal", "system", "missing", "ambiguous", "unmet", "foreign", "duplicate", "orphan"]
    rng.shuffle(cases)
    for case in cases:
        rows, report = _hub(rng)
        first, reader, last = rows[0]["data"]["seats"]
        end = rows.pop()
        tip = f"{rng.getrandbits(160):040x}"
        source, peer = PRIVATE + "-source", PRIVATE + "-peer"
        script = [
            ("task_add", None if case == "system" else first, dict(id=source, owner=first, needs=[])),
            ("task_add", reader, dict(id=peer, owner=reader, needs=[source])),
            ("task_claim", first, dict(id=source)),
            ("push", first, dict(new=tip)),
            ("task_done", first, {"id": source, "from": tip, "result": dict(path=PRIVATE)}),
            ("task_claim", reader, dict(id=peer)),
        ]
        if case == "duplicate":
            script.append(script[-1])
        if case == "unmet":
            script[-2], script[-1] = script[-1], script[-2]
        if case == "missing":
            script[4][2]["from"] = None
        if case == "ambiguous":
            script.insert(3, script[3])
        if case == "foreign":
            script[-1] = ("task_claim", last, dict(id=peer))
        if case == "orphan":
            script[1][2]["needs"] = [PRIVATE]
        base = len(rows) + 1
        for kind, seat, data in script:
            rows.append(dict(ts=end["ts"], kind=kind, seat=seat, data=data))
        native, out = root / case / "native", root / case / "out"
        _write(native, [*rows, end], report)
        try:
            info = harbor_export.export_target(native, out, atif_v2=True, task_links=True)["trials"][0]
        except ValueError:
            assert case in ("unmet", "duplicate", "foreign", "orphan") and not list(out.iterdir())
            continue
        assert case in ("normal", "system", "missing", "ambiguous")
        result = json.loads((out / info["trial_name"] / "result.json").read_bytes())
        assert PRIVATE not in rt_common.canon(result) and tip not in rt_common.canon(result)
        board = result["task_links"]
        assert len(board) == 2 and board[0]["system"] == (case == "system") and board[1]["needs"] == [base]
        assert board[0]["cited_push"] == (base + 3 if case in ("normal", "system") else None)
        assert info["task_links_sha256"] == rt_common.sha256_text(rt_common.canon(board))


def _archive(folder: Path) -> dict[str, bytes]:
    paths = sorted(folder.rglob("*"))
    assert 0 < len(paths) < 100
    return {str(p.relative_to(folder)): p.read_bytes() for p in paths if p.is_file()}


def _input_fault(base: Path, plan: Path, fault: str) -> None:
    from . import harbor_inputs

    output = base.parent / ("out-" + fault)
    old = plan.read_bytes()
    body = json.loads(old)["body"]
    receipt = plan
    victim = base / "skip/summary.json" if fault == "skip" else base / "renamed/events.jsonl"
    original = victim.read_bytes()
    if fault in ("skip", "bytes"):
        victim.write_bytes(original + b" ")
    if fault in ("malformed", "duplicate", "schema", "changed", "digest"):
        receipt = plan.with_name(fault + ".json")
        if fault == "duplicate":
            body["pairs"].append(body["pairs"][0])
        if fault == "schema":
            body["schema"] = "unrecognized"
        if fault == "changed":
            body["included"] = ["c" * 64]
        if fault == "digest":
            body["pairs"][0][1] = 7
        receipt.write_bytes(old[:-8] if fault == "malformed" else harbor_inputs._encode(body))
    if fault == "symlink":
        receipt = plan.with_name("pointer")
        receipt.symlink_to(plan)
    if fault == "stale":
        output.mkdir()
        (output / "prior").write_bytes(original)
    if fault == "copy":
        (base / "copy").mkdir()
        for name in ("events.jsonl", "summary.json"):
            (base / "copy" / name).write_bytes((base / "renamed" / name).read_bytes())
    try:
        harbor_export.export_target(base, output, 1 if fault == "limit" else 2, atif_v2=True, skip_roster_mismatch=True,
                                    replay_inputs=receipt, task_links=fault == "option")
    except ValueError:
        assert plan.read_bytes() == old
        if fault == "stale":
            assert _archive(output) == {"prior": original}
        else:
            assert not output.exists()
    else:
        raise AssertionError(f"accepted {fault}")
    if fault in ("skip", "bytes"):
        victim.write_bytes(original)
    if fault == "copy":
        (base / "copy").rename(base.parent / "duplicate-copy")


def _summary_faults(root: Path, rng: Random) -> None:
    from contextlib import redirect_stderr
    from io import StringIO

    run, out, plan = root / "native", root / "job" / "export", root / "pins" / "receipt"
    _write(run, *_hub(rng))
    existing = root / "prior"
    existing.write_bytes(b"prior\n")
    paths = [out.parent, out / "file", plan.parent, plan, plan / "summary", existing]
    rng.shuffle(paths)
    for path in paths:
        with redirect_stderr(StringIO()):
            try:
                harbor_export.main(["--target", str(run), "--out", str(out), "--record-inputs", str(plan),
                                    "--out-md", str(path), "--atif-v2"])
            except SystemExit as error:
                assert error.code == 2 and not out.exists() and not plan.exists()
                assert existing.read_bytes() == b"prior\n"
            else:
                raise AssertionError("accepted conflicting summary path")


def _capture_race(root: Path, rng: Random) -> None:
    cases = ["directory", "priority", "report", "events"]
    rng.shuffle(cases)
    for change in cases:
        _interrupt_capture(root / change, rng, change)


def _interrupt_capture(base: Path, rng: Random, change: str) -> None:
    from unittest.mock import patch

    from . import harbor_inputs

    first, second, out, plan = (base / k for k in ("first", "second", "export", "plan"))
    for run in (first, second):
        rows, report = _hub(rng)
        _write(run, rows, report)
        info = run / "summary.json"
        record = json.loads(info.read_bytes())
        del record["wal_head"]
        record.update(reward=int(run == second))
        info.write_text(rt_common.canon(record))
    if change == "priority":
        (first / "summary.json").rename(first / "report.json")
    read = harbor_inputs._read

    def race(path: Path, limit: int, expected: tuple[int, ...] | None = None) -> bytes:
        data = read(path, limit, expected)
        if path == first / "events.jsonl":
            if change == "directory":
                first.rename(base / "old")
                second.rename(first)
            else:
                name = "events.jsonl" if change == "events" else "summary.json"
                (second / name).replace(first / name)
        return data

    with patch.object(harbor_inputs, "_read", race):
        try:
            harbor_export.export_target(first, out, atif_v2=True, record_inputs=plan)
        except ValueError as error:
            assert "changed" in str(error) and not plan.exists() and not out.exists()
        else:
            raise AssertionError("mixed two native runs during capture")


def _selection(root: Path, rng: Random) -> None:
    base, record, replay, plan = (root / k for k in ("live", "record", "replay", "receipt"))
    _write(base / "first", *_hub(rng))
    _write(base / "skip", *_team_report(rng, "one"))
    original = harbor_export.export_target(base, record, 2, atif_v2=True, skip_roster_mismatch=True, record_inputs=plan)
    assert original["selected"] == 2 and original["trial_count"] == 1 and plan.stat().st_mode & 0o777 == 0o600
    assert PRIVATE not in plan.read_text() and str(root) not in plan.read_text()
    (base / "first").rename(base / "renamed")
    _write(base / "addition", *_hub(rng))
    for label, size in (("empty", 0), ("large", (64 << 20) + 1)):
        incomplete = base / label
        incomplete.mkdir()
        (incomplete / "summary.json").write_text("{}")
        with (incomplete / "events.jsonl").open("xb") as f:
            f.truncate(size)
    later = harbor_export.export_target(base, replay, 2, atif_v2=True, skip_roster_mismatch=True, replay_inputs=plan)
    assert later == original and _archive(record) == _archive(replay)
    for label in ("empty", "large"):
        (base / label).rename(root / label)
    other = harbor_export.export_target(base, root / "prefix", 2, atif_v2=True, skip_roster_mismatch=True)
    assert other["trial_count"] == 2
    faults = ["skip", "bytes", "malformed", "duplicate", "schema", "changed", "digest", "symlink",
              "stale", "copy", "limit", "option"]
    rng.shuffle(faults)
    for fault in faults:
        _input_fault(base, plan, fault)
        assert _archive(record) == _archive(replay)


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
        _reward_domain(home / "rewards", Random(seed))
        _board(home / "board", Random(seed))
        _selection(home / "selection", Random(seed))
        _capture_race(home / "capture", Random(seed))
        _summary_faults(home / "overlap", Random(seed))
        _review_cases(home / "review", Random(seed))
        _review_faults(home / "invalid", Random(seed))
        (trial / "extra").symlink_to(run / "summary.json")
        try:
            harbor_export.export_run(run, out, atif_v2=True)
        except FileExistsError:
            assert (trial / "extra").is_symlink()
        else:
            raise AssertionError("accepted a changed export")
