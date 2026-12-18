from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import review_impact, review_trace, trace_report
from .rt_common import GENESIS, canon, make_row, sha256_text

Row = dict[str, Any]
Tamper = Callable[[Row], Any]
SEEDS = (2026121711, 2026121712, 2026121713)
PRIVATE = "PRIVATE-TRIAL-TEXT"
SEATS = ["alice", "bob"]
TASK = "ledger-write-skew"
KINDS = ("push", "send", "recv", "task_done", "claim", "release")
IMAGE_A, IMAGE_B = "sha256:" + sha256_text("image-a"), "sha256:" + sha256_text("image-b")
VERIFIER_A, VERIFIER_B = sha256_text("verifier-a"), sha256_text("verifier-b")
STATES: dict[str, tuple[dict[str, bool], list[str]]] = {
    "P": ({"ledger": True, "unit": True}, []),
    "U": ({"ledger": True, "unit": False}, ["check_failed:unit"]),
    "L": ({"ledger": False, "unit": True}, ["check_failed:ledger"]),
    "B": ({"ledger": False, "unit": False}, ["check_failed:ledger", "check_failed:unit"]),
    "M": ({"ledger": True, "unit": True}, ["ledger_missing"]),
    "X": ({"ledger": True, "unit": True}, ["ledger_missing", "stale_read"]),
}
GRADE = {key: int(not failures and all(checks.values())) for key, (checks, failures) in STATES.items()}


def _spec(token: str, kinds: list[str], states: str, **extra: Any) -> Row:
    assert len(states) == len(kinds) + 1 and set(states) <= set(STATES)
    return {"token": token, "kinds": kinds, "states": states, "lead": 0, "image": IMAGE_A, "verifier": VERIFIER_A,
            "boundary": "inferred_session_start", **extra}


def _rows(spec: Row) -> list[Row]:
    lead = spec["lead"]
    entries: list[tuple[str, str | None, Row]] = [("world_started", None, {"seats": SEATS, "token": spec["token"]})]
    entries += [("push", SEATS[i % 2], {"n": i}) for i in range(lead)]
    entries += [(kind, SEATS[i % 2], {"n": lead + i}) for i, kind in enumerate(spec["kinds"])]
    entries.append(("world_closed", None, {"refs": {}}))
    rows: list[Row] = []
    previous = GENESIS
    for seq, (kind, seat, data) in enumerate(entries, 1):
        row = make_row(previous, seq, 100.0 + seq, kind, seat, data)
        rows.append(row)
        previous = row["entry_hash"]
    return rows


def _points(spec: Row, window: list[Row], original: Row, task: str) -> list[Row]:
    token = spec["token"]
    points: list[Row] = []
    previous: Row | None = None
    ref = sha256_text(token)[:40]
    for offset, (event, state) in enumerate(zip(window, spec["states"], strict=True)):
        checks, failures = STATES[state]
        grade = float(GRADE[state])
        if event["kind"] == "push":
            ref = sha256_text(f"{token}/{event['seq']}")[:40]
        refs = {"refs/heads/main": ref}
        last = offset == len(window) - 1
        files = {"task.json": task, "reward.json": original["reward.json"],
                 "events.jsonl": original["events.jsonl"] if last else sha256_text(f"{token}/prefix/{event['seq']}"),
                 "repo.bundle": original["repo.bundle"] if last else sha256_text(f"{token}/bundle/{ref}")}
        receipt: Row = {"checks": dict(checks), "failures": list(failures), "prefix_refs": refs}
        receipt.update({"replayed_reward": grade, "files_sha256": files} if last
                       else {"grade": grade, "prefix_files_sha256": files})
        points.append(review_trace._point(event, receipt, {"ledger", "unit"}, SEATS, refs, previous))
        previous = receipt
    return points


def _trace(spec: Row) -> Row:
    token, rows = spec["token"], _rows(spec)
    first = spec["lead"] + 2
    original = {name: sha256_text(f"{token}/{name}") for name in ("summary.json", "events.jsonl", "repo.bundle", "reward.json")}
    task = sha256_text(f"{token}/task.json")
    points = _points(spec, rows[first - 1:], original, task)
    changes = [p["event"] for p in points if p["grade_changed"]]
    before, final = points[0]["grade"], points[-1]["grade"]
    explicit = spec["boundary"] == "explicit_event"
    return {"schema": trace_report.SOURCE_SCHEMA, "status": "traced", "reason": "complete", "events": points,
            "limitation": review_trace.LIMITATION, "task": TASK, "mode": "team", "orchestration_mode": "team-falsify",
            "boundary": spec["boundary"], "from_event": first, "through_event": len(rows),
            "required_events": len(rows) - first + 1, "max_events": 16, "before": before, "final": final,
            "transition": review_impact.TRANSITIONS[int(before), int(final)],
            "original_reward": spec.get("recorded", final), "first_grade_change": changes[0] if changes else None,
            "grade_changes": changes, "reversals": changes[1:], "image": spec["image"],
            "runtime": ["3.12.8", "git version 2.47.1"], "grader_source_sha256": sha256_text("grader"),
            "verifier_sha256": spec["verifier"], "task_sha256": task, "config_sha256": sha256_text(f"{token}/config"),
            "original_files_sha256": original, "original_event_head": rows[-1]["entry_hash"],
            "review_header_sha256": None if explicit else sha256_text(f"{token}/review")}


def _unmeasured(reason: str, first: int | None = None, through: int = 0, **extra: Any) -> Row:
    row: Row = {"schema": trace_report.SOURCE_SCHEMA, "status": "unmeasured", "reason": reason, "events": [],
                "limitation": review_trace.LIMITATION, **extra}
    if first is not None:
        row.update(task=TASK, mode="team", orchestration_mode="team-falsify", boundary="inferred_session_start",
                   from_event=first, through_event=through, required_events=through - first + 1, max_events=16)
    return row


def _fixed(seed: int) -> dict[str, Row]:
    a = _trace(_spec(f"{seed}/a", ["push", "send", "push"], "PUPP", lead=1))
    rows = {"a": a, "a2": json.loads(canon(a)),
            "b": _trace(_spec(f"{seed}/b", ["push", "task_done"], "UPP", recorded=1.0)),
            "b2": _trace(_spec(f"{seed}/b", ["push", "task_done"], "UUU", recorded=1.0, image=IMAGE_B)),
            "c": _trace(_spec(f"{seed}/c", ["push", "push"], "LBB")),
            "d": _trace(_spec(f"{seed}/d", ["push", "recv"], "MXX")),
            "e": _trace(_spec(f"{seed}/e", ["push"], "PP", boundary="explicit_event")),
            "f": _trace(_spec(f"{seed}/f", ["push", "push"], "PPU", recorded=1.0, verifier=VERIFIER_B)),
            "g": {**_trace(_spec(f"{seed}/g", ["push", "task_done"], "UPP")), "synthetic_demo": True},
            "u1": _unmeasured("timeout", 2, 6, failed_event=3), "u2": _unmeasured("event_limit_exceeded", 2, 21),
            "u3": _unmeasured("invalid_boundary")}
    for row in rows.values():
        assert review_trace._text(row)
    return rows


def _write(path: Path, rows: list[Row]) -> bytes:
    data = "".join(canon(row) + "\n" for row in rows).encode("utf-8")
    path.write_bytes(data)
    return data


def _cli(*args: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = trace_report.main(list(args))
    return code, out.getvalue(), err.getvalue()


def _rejected(path: Path, data: bytes, root: Path, label: str) -> None:
    path.write_bytes(data)
    code, out, err = _cli(str(path))
    assert code == 2 and not out and err.startswith("trace-report: "), (label, err)
    assert PRIVATE not in err and str(root) not in err and err[-1] == "\n" and err.count("\n") == 1, label


def _expected() -> tuple[Row, Row]:
    counts = {"traced": 8, "grade_changed": 4, "multiple_changes_or_reversals": 2, "returned_to_start": 2,
              "recorded_close_differs": 2,
              "no_grade_change": {"check_changes": 1, "failure_changes": 2, "either": 2, "events": 2},
              "transitions": {"still_failed": 3, "improved": 1, "regressed": 1, "still_passed": 3},
              "first_change_kind": {"send": 2, "task_done": 1, "world_closed": 1},
              "change_kind": {"push": 2, "send": 2, "task_done": 1, "world_closed": 1}}
    unique = {"traced": 5, "grade_changed": 2, "multiple_changes_or_reversals": 1, "returned_to_start": 1,
              "recorded_close_differs": 1,
              "no_grade_change": {"check_changes": 1, "failure_changes": 2, "either": 2, "events": 2},
              "transitions": {"still_failed": 2, "improved": 0, "regressed": 1, "still_passed": 2},
              "first_change_kind": {"send": 1, "world_closed": 1},
              "change_kind": {"push": 1, "send": 1, "world_closed": 1}}
    return counts, unique


def _check_fixed(root: Path, seed: int, rng: random.Random) -> dict[str, Row]:
    rows = _fixed(seed)
    labels = list(rows)
    rng.shuffle(labels)
    line = {label: n for n, label in enumerate(labels, 1)}
    source = root / "fixed.jsonl"
    data = _write(source, [rows[label] for label in labels])
    report, cases = trace_report.summarize(source)
    counts, unique = _expected()
    assert report["counts"] == counts and report["unique_counts"] == unique, report
    assert report["lines"] == 12 and report["traced"] == 8 and report["synthetic_excluded"] == 1
    assert report["reasons"] == {"event_limit_exceeded": 1, "invalid_boundary": 1, "timeout": 1}
    assert report["boundaries"] == {"explicit_event": 1, "inferred_session_start": 7}
    groups = sorted([{"lines": sorted([line["a"], line["a2"]]), "conflicts": []},
                     {"lines": sorted([line["b"], line["b2"]]), "conflicts": ["grades", "checks", "build"]}],
                    key=lambda group: group["lines"])
    duplicates = report["duplicates"]
    assert duplicates["repeated"] == groups and duplicates["extra_copies"] == 2
    assert duplicates["conflicting"] == 1 and duplicates["unique_evidence"] == 6
    assert sorted((b["image"], b["counts"]["traced"]) for b in report["builds"]) == sorted([(IMAGE_A, 7), (IMAGE_B, 1)])
    assert report["mixed_verifiers"] == [{"task": TASK, "mode": "team", "orchestration_mode": "team-falsify", "verifiers": 2}]
    assert report["workflows"] == [{"mode": "team", "orchestration_mode": "team-falsify", "counts": report["counts"]}]
    by_line = {case["line"]: case for case in cases}
    first = by_line[line["a"]]
    assert first["grade_changes"] == [4, 5] and first["change_kinds"] == ["send", "push"] and first["copies"] == 2
    assert [p["event"] for p in first["events"]] == [3, 4, 5, 6] and "graded_files_sha256" not in first["events"][0]
    assert by_line[line["d"]]["failure_change_without_grade_change"] and not by_line[line["d"]]["check_change_without_grade_change"]
    assert source.read_bytes() == data
    code, text, err = _cli(str(source))
    assert code == 0 and not err and str(root) not in text and PRIVATE not in text
    assert "duplicate_original_files" in text and "builds=2" in text and "mixed_verifiers" in text
    assert text.rstrip().endswith(review_trace.LIMITATION)
    code, raw, err = _cli(str(source), "--json")
    assert code == 0 and raw == canon(report) + "\n" and str(root) not in raw
    return rows


def _check_random(root: Path, seed: int, rng: random.Random) -> None:
    specs = []
    for index in range(8):
        length = rng.randint(1, 6)
        kinds = [rng.choice(KINDS) for _ in range(length)]
        states = "".join(rng.choice("PULBMX") for _ in range(length + 1))
        specs.append(_spec(f"{seed}/r{index}", kinds, states, lead=rng.randint(0, 3), recorded=float(rng.randint(0, 1))))
    source = root / "random.jsonl"
    rows = [_trace(spec) for spec in specs]
    for row in rows[::2]:
        row.update(mode="solo", orchestration_mode="review-loop")
    _write(source, rows)
    report, cases = trace_report.summarize(source)
    assert [(w["mode"], w["counts"]["traced"]) for w in report["workflows"]] == [("solo", 4), ("team", 4)]
    first: Counter[str] = Counter()
    kinds_changed: Counter[str] = Counter()
    transitions: Counter[str] = Counter()
    changed = multiple = 0
    for spec, case in zip(specs, cases, strict=True):
        grades = [GRADE[state] for state in spec["states"]]
        names = [*spec["kinds"], "world_closed"]
        moves = [names[i] for i in range(1, len(grades)) if grades[i] != grades[i - 1]]
        changed, multiple = changed + bool(moves), multiple + (len(moves) > 1)
        first.update(moves[:1])
        kinds_changed.update(moves)
        transitions[review_impact.TRANSITIONS[grades[0], grades[-1]]] += 1
        assert case["change_kinds"] == moves and len(case["events"]) == len(grades)
    counts = report["counts"]
    assert counts["grade_changed"] == changed and counts["multiple_changes_or_reversals"] == multiple
    assert counts["first_change_kind"] == dict(sorted(first.items()))
    assert counts["change_kind"] == dict(sorted(kinds_changed.items()))
    assert counts["transitions"] == {k: transitions[k] for k in trace_report.OUTCOMES}
    assert report["unique_counts"] == counts and not report["duplicates"]["repeated"]


def _swap(row: Row) -> None:
    events = row["events"]
    events[1], events[2] = events[2], events[1]


def _at(index: int, **change: Any) -> Tamper:
    return lambda row: row["events"][index].update(change)


def _traced_tampers() -> list[tuple[str, Tamper]]:
    return [
        ("extra_field", lambda r: r.update(trial=f"/tmp/{PRIVATE}")), ("missing_field", lambda r: r.pop("image")),
        ("schema", lambda r: r.update(schema="repo_suites.review-impact.v1")),
        ("reason", lambda r: r.update(reason="paired")), ("limitation", lambda r: r.update(limitation=PRIVATE)),
        ("grade_fraction", _at(1, grade=0.5)), ("grade_bool", _at(0, grade=True)),
        ("grade_flag", _at(2, grade_changed=False)), ("changes", lambda r: r.update(grade_changes=r["grade_changes"][:1])),
        ("reversals", lambda r: r.update(reversals=[])), ("first", lambda r: r.update(first_grade_change=r["from_event"])),
        ("float_marker", lambda r: r.update(first_grade_change=float(r["first_grade_change"]))),
        ("transition", lambda r: r.update(transition="improved")), ("before", lambda r: r.update(before=0.0)),
        ("event_gap", _at(1, event=99)), ("swap", _swap), ("unknown_kind", _at(1, kind="unknown_operation")),
        ("hash_repeat", lambda r: r["events"][1].update(entry_hash=r["events"][0]["entry_hash"])),
        ("head", lambda r: r.update(original_event_head="a" * 64)), ("source", _at(0, source="recorded_close")),
        ("changed_checks", _at(1, changed_checks={})),
        ("changed_checks_int", _at(1, changed_checks={"unit": {"before": 1, "after": 0}})),
        ("failures_added", _at(1, failures_added=2)), ("pass_with_failures", _at(0, failure_count=1)),
        ("check_value", _at(0, checks={"ledger": True, "unit": 1})), ("check_name", _at(0, checks={PRIVATE + " x": True})),
        ("seat_path", _at(1, seat=f"/tmp/{PRIVATE}")), ("kind_text", _at(1, kind=PRIVATE)), ("close_moved", _at(3, kind="push")),
        ("required", lambda r: r.update(required_events=r["required_events"] + 1)),
        ("max_events", lambda r: r.update(max_events=3)), ("runtime", lambda r: r.update(runtime=[PRIVATE + "\n", "git"])),
        ("image", lambda r: r.update(image="pilot:latest")),
        ("reward_file", lambda r: r["events"][0]["graded_files_sha256"].update({"reward.json": "b" * 64})),
        ("final_events", lambda r: r["events"][-1]["graded_files_sha256"].update({"events.jsonl": "c" * 64})),
        ("task_file", lambda r: r.update(task_sha256="d" * 64)),
        ("original_files", lambda r: r["original_files_sha256"].pop("summary.json")),
        ("synthetic_false", lambda r: r.update(synthetic_demo=False)), ("refs_changed", _at(1, refs_changed=None)),
        ("recorded_reward", lambda r: r.update(original_reward=2)),
    ]


def _unmeasured_tampers() -> list[tuple[str, Tamper]]:
    return [
        ("events", lambda r: r.update(events=[{}])), ("score", lambda r: r.update(before=1)),
        ("reason_text", lambda r: r.update(reason=PRIVATE)), ("partial_window", lambda r: r.pop("task")),
        ("failed_event", lambda r: r.update(failed_event=r["through_event"] + 1)),
        ("limit_reason", lambda r: r.update(reason="event_limit_exceeded")),
        ("complete", lambda r: r.update(reason="complete")), ("status", lambda r: r.update(status="graded")),
        ("unmeasured_limitation", lambda r: r.update(limitation=PRIVATE)),
    ]


def _check_tampers(root: Path, rows: dict[str, Row], rng: random.Random) -> None:
    path = root / "tampered.jsonl"
    cases = [("a", name, change) for name, change in _traced_tampers()]
    cases += [("u1", name, change) for name, change in _unmeasured_tampers()]
    cases.append(("u3", "window_free_failed_event", lambda r: r.update(failed_event=3)))
    rng.shuffle(cases)
    for base, name, change in cases:
        row = json.loads(canon(rows[base]))
        change(row)
        _rejected(path, (canon(rows["c"]) + "\n" + canon(row) + "\n").encode("utf-8"), root, name)
    forged = json.loads(canon(rows["b"]))
    forged["events"][0]["entry_hash"] = "e" * 64
    relabeled = json.loads(canon(rows["b"]))
    relabeled["config_sha256"] = "f" * 64
    for label, copy in (("forged_event", forged), ("relabeled_config", relabeled)):
        _write(path, [copy])
        assert trace_report.summarize(path)[0]["traced"] == 1
        _rejected(path, _write(path, [rows["b"], copy]), root, label)
    summary = json.loads(canon(rows["c"]))
    summary["original_files_sha256"]["summary.json"] = "9" * 64
    _write(path, [rows["c"], summary])
    report, _ = trace_report.summarize(path)
    assert report["duplicates"]["repeated"] == [{"lines": [1, 2], "conflicts": []}]


def _check_overlaps(root: Path, seed: int, rng: random.Random) -> None:
    token = f"{seed}/overlap"
    run = _trace(_spec(token, ["push", "push", "task_done"], "MMMM"))
    source = root / "overlaps.jsonl"
    short = json.loads(canon(run))
    short.update(boundary="explicit_event", from_event=3, required_events=3, review_header_sha256=None,
                 events=short["events"][1:])
    short["events"][0]["refs_changed"] = None
    swap = json.loads(canon(run))
    swap["events"][1].update(failures_added=1, failures_cleared=1)
    later = json.loads(canon(swap))
    later["events"][rng.randrange(2, 4)].update(failures_added=1, failures_cleared=1)
    refs = json.loads(canon(short))
    refs["events"][1]["refs_changed"] = not refs["events"][1]["refs_changed"]
    groups = [([run, swap], ["checks"]), ([run, short], ["window"]), ([short, swap], ["window"]),
              ([run, dict(run, orchestration_mode=None)], ["workflow"]), ([short, refs], ["refs"]),
              ([run, short, swap], ["window", "checks"]), ([short, later], ["window", "checks"]),
              ([run, swap, short, later, refs], ["window", "checks", "refs"])]
    for members, expected in groups:
        rng.shuffle(members)
        for ordered in (members, members[::-1]):
            _write(source, ordered)
            report, _ = trace_report.summarize(source)
            duplicates = report["duplicates"]
            assert duplicates["repeated"] == [{"lines": list(range(1, len(members) + 1)), "conflicts": expected}]
            assert duplicates["conflicting"] == 1 and report["unique_counts"]["traced"] == 0
            assert report["counts"]["traced"] == len(members)


def _check_input(root: Path, rows: dict[str, Row]) -> None:
    path = root / "input.jsonl"
    valid = canon(rows["a"]).encode("utf-8")
    bad: list[tuple[str, bytes]] = [
        ("empty", b""), ("duplicate_key", b'{"schema":"a","schema":"b"}\n'), ("list", b"[1]\n"),
        ("nan", valid[:-1] + b',"x":NaN}\n'), ("blank", valid + b"\n\n" + valid + b"\n"),
        ("utf8", b"\xff\n"), ("deep", b"[" * 200_000 + b"\n"), ("private", f'"{PRIVATE}"\n'.encode()),
        ("objects", b'{"a":[' + b",".join([b"{}"] * (trace_report.MAX_LINE_OBJECTS + 1)) + b"]}\n"),
        ("long_line", b"{" + b" " * trace_report.MAX_LINE + b"}\n"),
        ("many_lines", b"{}\n" * (trace_report.MAX_LINES + 1)),
    ]
    for label, data in bad:
        _rejected(path, data, root, label)
    path.write_bytes(valid)
    report, cases = trace_report.summarize(path)
    assert report["traced"] == 1 and len(cases) == 1 and cases[0]["copies"] == 1
    link = root / "link.jsonl"
    link.symlink_to(path)
    code, out, err = _cli(str(link))
    assert code == 2 and not out and str(root) not in err
    code, out, err = _cli(str(root))
    assert code == 2 and not out and str(root) not in err
    _write(path, [rows["u1"], rows["u2"]])
    empty, none = trace_report.summarize(path)
    assert not none and empty["traced"] == 0 and empty["unmeasured"] == 2 and empty["counts"]["grade_changed"] == 0


def _check_html(root: Path, rows: dict[str, Row], rng: random.Random) -> None:
    source, target = root / "display.jsonl", root / "report.html"
    seq = rng.sample(["a", "b", "c", "d", "u1", "u2"], 6)
    _write(source, [rows[k] for k in seq])
    original = source.read_bytes()
    cmd = (str(source), "--json", "--html", str(target))
    code, raw, err = _cli(*cmd)
    assert code == 0 and not err and json.loads(raw)["traced"] == 4
    body = target.read_text(encoding="utf-8")
    assert "Which event changed the result?" in body and "Content-Security-Policy" in body
    assert PRIVATE not in body and str(root) not in body and "innerHTML" not in body
    assert rows["a"]["original_event_head"] in body
    code, raw, err = _cli(*cmd)
    assert code == 2 and not raw and "output exists" in err
    assert target.read_text(encoding="utf-8") == body and source.read_bytes() == original
    other = root / "foreign.html"
    other.symlink_to(target)
    assert _cli(*cmd[:-1], str(other))[0] == 2 and target.read_text(encoding="utf-8") == body
    invalid = root / "bad-output.html"
    _write(source, [rows["c"], dict(rows["a"], status="unknown")])
    assert _cli(*cmd[:-1], str(invalid))[0] == 2 and not invalid.exists()
    _write(source, [rows["u1"]])
    code, raw, err = _cli(*cmd[:-1], str(root / "unmeasured.html"))
    assert code == 0 and not err and json.loads(raw)["unmeasured"] == 1


def _run(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    root.mkdir(parents=True)
    rows = _check_fixed(root, seed, rng)
    _check_random(root, seed, rng)
    _check_tampers(root, rows, rng)
    _check_input(root, rows)
    _check_html(root, rows, rng)
    _check_overlaps(root, seed, rng)


def run_dst(root: Path) -> None:
    for seed in SEEDS:
        _run(root / str(seed), seed)
