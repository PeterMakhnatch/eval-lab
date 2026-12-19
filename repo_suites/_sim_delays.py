from __future__ import annotations

import json
import random
from pathlib import Path

from . import _sim_message_report as sim
from . import message_impact, message_report
from .rt_common import canon, sha256_text

Row = message_report.Row
SEEDS = (2026121912, 2026121913)
ARM = message_impact.DELAY_ARM


def _edit(token: str, transition: str, read: int) -> Row:
    assert transition in ("00", "01", "10", "11") and read in (0, 1, 2)
    row = sim.receipt(token, transition + transition[1])
    seq, cutoff, count, timely = ((12, 13, 1, 1), (11, 20, 2, 3), (15, 22, 1, 3))[read]
    timing = {"messages": count,
              "original": dict(receipt_seq=seq, recipient_last_push_seq=cutoff, timely_deliveries=timely),
              ARM: dict(receipt_seq=cutoff, recipient_last_push_seq=cutoff - 1, timely_deliveries=timely - count)}
    grades = row["grades"]
    edit = dict(grades["without_receives"], removed_events=0, event_head=sha256_text(f"{token}-{seq}-head"),
                events_sha256=sha256_text(f"{token}-{seq}-events"))
    controls = {"original": grades["original"], ARM: edit, "repeat": grades["repeat"]}
    return dict(row, schema=message_impact.V4, limitation=message_impact.DELAY_LIMIT, grades=controls,
                delay_receipt=timing, receives=2 if read else 1, deliveries=timely, sends=timely)


def _missing() -> Row:
    return dict(sim.missing(), schema=message_impact.V4, limitation=message_impact.DELAY_LIMIT,
                reason="timeout", failed_arm=ARM)


def _coverage(root: Path, source: Path, seed: int, rng: random.Random) -> None:
    key = str(seed)
    partial = [dict(_edit(key, change, i), stored_reward=0) for i, change in enumerate(("10", "11"), 1)]
    stable, gained = _edit(key + "-a", "00", 0), _edit(key + "-b", "01", 0)
    stable["historical_verifier_sha256"] = stable["current_verifier_sha256"]
    older = sha256_text("older")
    if seed % 2:
        gained["historical_verifier_sha256"] = older
    else:
        for item in partial:
            item["historical_verifier_sha256"] = older
    missing = dict(sim.missing(), schema=message_impact.V4, limitation=message_impact.DELAY_LIMIT, reason="inbox_would_change")
    rows = [stable, gained, *partial, dict(partial[1]), dict(stable), missing, _missing(), _missing()]
    rng.shuffle(rows)
    for order in (rows, rows[::-1]):
        data = sim._write(source, order)
        report, cases = message_report.summarize(source)
        assert source.read_bytes() == data and report["schema"] == "repo_suites.delay-report.v1"
        assert report["limitation"] == message_report.DELAY_NOTE and report["lines"] == 9
        assert report["runs"] == 3 and report["edits"] == len(cases) == 4 and report["duplicate_copies"] == 2
        code, out, err = sim._cli(str(source), "--control-split", "--json")
        assert code == 0 and not err
        controls = json.loads(out)
        assert controls["runs"] == 3 and controls["recorded_mismatches"] == 1
        task = controls["by_task"][stable["task"]]
        flip, = (g for g in task["groups"] if g["stored"] != g["replayed"])
        assert flip["runs"] == len(flip["control_lines"]) == 1
        assert flip["edits"][ARM] == dict(measured=2, gained=0, lost=1, changed_lines=[order.index(partial[0]) + 1])
        assert report["conflicting_line_count"] == 0 and not report["conflicting_lines"]
        assert report["transitions"] == {"00": 1, "01": 1, "10": 1, "11": 1}
        assert report["unmeasured"] == 3 and report["reasons"] == {"inbox_would_change": 1, "timeout": 2}
        assert report["recorded_mismatches"] == report["unknown_historical_verifier"] == report["changed_historical_verifier"] == 1
        used = []
        for case in cases:
            row = order[case["line"] - 1]
            expected = [i for i, item in enumerate(order, 1) if item == row]
            assert case["line"] in expected and case["lines"] == expected and row["status"] == "compared"
            assert all(case[k] == value for k, value in row.items())
            used.extend(expected)
        assert sorted(used) == [i for i, row in enumerate(order, 1) if row["status"] == "compared"]
    target = root / "delays.html"
    code, out, err = sim._cli(str(source), "--json", "--html", str(target))
    assert code == 0 and not err and json.loads(out) == report
    body = target.read_text()
    assert "SECRET" not in body + out and str(root) not in body + out and "Content-Security-Policy" in body
    assert stable["original_files_sha256"]["events.jsonl"] not in out
    payload = json.loads(body.split('id="receipts">', 1)[1].split("</script>", 1)[0])
    assert payload["summary"] == report and len(payload["cases"]) == report["edits"]
    for visible, row in zip(payload["cases"], cases, strict=True):
        assert visible["lines"] == row["lines"] and visible["moved"] == row["delay_receipt"]["messages"]
        assert visible["timely"] == [row["delay_receipt"][name]["timely_deliveries"] for name in ("original", ARM)]
        assert visible["control"] == visible["repeat"] == row["grades"]["original"]["grade"]
        assert visible["delayed"] == row["grades"][ARM]["grade"] and visible["saved"] == row["stored_reward"]
    assert sim._cli(str(source), "--html", str(target))[0] == 2 and target.read_text() == body
    code, out, err = sim._cli(str(source))
    assert code == 0 and not err and report["limitation"] in out and "SECRET" not in out


def _conflicts(source: Path, seed: int, rng: random.Random) -> None:
    key = str(seed)
    first, second = _edit(key, "10", 1), _edit(key, "11", 2)
    other = _edit(key + "-other", "01", 0)
    for conflict in (_edit(key, "11", 1), dict(second, stored_reward=0)):
        rows = [first, second, dict(second), conflict, other]
        rng.shuffle(rows)
        sim._write(source, rows)
        report, cases = message_report.summarize(source)
        keep = rows.index(other) + 1
        assert report["runs"] == report["edits"] == len(cases) == 1 and cases[0]["lines"] == [keep]
        assert report["conflicting_lines"] == [[i for i in range(1, 6) if i != keep]]
        assert report["conflicting_line_count"] == 4 and report["duplicate_copies"] == 0
        assert report["unknown_historical_verifier"] == 1 and report["recorded_mismatches"] == 0
        assert report["transitions"] == {"00": 0, "01": 1, "10": 0, "11": 0}
    variants = [dict(second, stored_reward=0), dict(_edit(key, "01", 2), stored_reward=1)]
    over = json.loads(canon(second))
    over["delay_receipt"]["messages"] = 2
    over["delay_receipt"][ARM]["timely_deliveries"] = 1
    variants.append(over)
    for cutoff in (20, 24):
        other_read = json.loads(canon(second))
        data = other_read["delay_receipt"]
        data["original"].update(receipt_seq=15 if cutoff == 20 else 20, recipient_last_push_seq=cutoff)
        data[ARM].update(receipt_seq=cutoff, recipient_last_push_seq=cutoff - 1)
        variants.append(other_read)
    for field in ("event_head", "events_sha256"):
        shared = json.loads(canon(second))
        shared["grades"][ARM][field] = first["grades"][ARM][field]
        variants.append(shared)
    for variant in variants:
        sim._write(source, [first, variant])
        report, cases = message_report.summarize(source)
        assert report["conflicting_lines"] == [[1, 2]] and report["edits"] == report["runs"] == 0 and not cases
    sim._write(source, [_missing()])
    report, cases = message_report.summarize(source)
    assert report["unmeasured"] == 1 and report["runs"] == report["edits"] == 0 and not cases
    assert sum(report["transitions"].values()) == 0 and sim._cli(str(source), "--json")[0] == 0


def _faults(root: Path, source: Path, seed: int, rng: random.Random) -> None:
    row = _edit(str(seed), "10", 0)
    old = row["grades"]["original"]
    timing = "delay_receipt."
    faults = [
        (timing + "original.receipt_seq", 13), (timing + "original.receipt_seq", 0),
        (timing + "original.recipient_last_push_seq", 14), (timing + "original.timely_deliveries", 2),
        (timing + "delayed_receipt.receipt_seq", 14), (timing + "delayed_receipt.recipient_last_push_seq", 13),
        (timing + "delayed_receipt.timely_deliveries", 1), (timing + "delayed_receipt.timely_deliveries", False),
        (timing + "messages", True), (timing + "messages", 0), (timing + "messages", 2), (timing + "messages", 1.0),
        ("grades.repeat.grade", 0), ("grades.repeat.event_head", sha256_text("other")), ("grades.original.grade", True),
        ("grades.delayed_receipt.grade_changed", False), ("grades.delayed_receipt.grade_changed", 1),
        ("grades.delayed_receipt.removed_events", 1), ("grades.delayed_receipt.added", 0),
        ("grades.delayed_receipt.event_head", old["event_head"]), ("grades.delayed_receipt.events_sha256", old["events_sha256"]),
        ("original_files_sha256", {}), ("original_files_sha256", dict(row["original_files_sha256"], extra=sha256_text("other"))),
        ("grades.original.events_sha256", sha256_text("wrong")), ("grades.delayed_receipt", None),
        ("limitation", "SECRET"), ("delay_receipt", {}), (timing + "original.extra", "SECRET"),
        ("receives", 2), ("sends", 0), ("deliveries", True), ("executable_checks", {"unit": False}),
        ("task", "</script>SECRET"), ("synthetic_demo", True), ("synthetic_demo", False), ("extra", "SECRET"),
    ]
    rng.shuffle(faults)
    for path, value in faults:
        altered = json.loads(canon(row))
        field = altered
        parts = path.split(".")
        for key in parts[:-1]:
            field = field[key]
        field[parts[-1]] = value
        sim._reject(root, source, sim._write(source, [altered]))
    other = _edit(str(seed + 1), "11", 0)
    for key in ("current_verifier_sha256", "task_sha256", "grader_source_sha256", "image", "runtime"):
        changed = ["other", "git"] if key == "runtime" else ("sha256:" if key == "image" else "") + sha256_text("mixed")
        sim._reject(root, source, sim._write(source, [row, dict(other, **{key: changed})]))
    meta = {k: sha256_text(k) for k in ("id", "names_sha256", "options_sha256", "selection_sha256")}
    batch = dict(meta, index=1, size=1)
    batch["receipt_sha256"] = sha256_text(canon([batch, row]))
    for invalid in (dict(row, batch=batch), dict(_missing(), failed_arm="without_receives"), dict(_missing(), reason="SECRET"),
                    dict(_missing(), grades=row["grades"]), dict(_missing(), synthetic_demo=True)):
        sim._reject(root, source, sim._write(source, [invalid]))
    v1 = sim.receipt(str(seed), "110")
    for legacy in (v1, sim._marked(v1), sim._tagged(v1, 1, True)):
        for mixed in ([row, legacy], [legacy, row]):
            sim._reject(root, source, sim._write(source, mixed))
    for broken in (b'{"schema":"SECRET","schema":2}', b'{"SECRET":', b"null", b"\x80"):
        sim._reject(root, source, sim._write(source, [row]) + broken)


def simulate(root: Path) -> None:
    for seed in SEEDS:
        folder = root / str(seed)
        folder.mkdir(parents=True)
        source, rng = folder / "SECRET-input.jsonl", random.Random(seed)
        _coverage(folder, source, seed, rng)
        _conflicts(source, seed, rng)
        _faults(folder, source, seed, rng)
