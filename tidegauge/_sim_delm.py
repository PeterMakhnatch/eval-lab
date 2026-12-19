from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import delm

Row = dict[str, Any]
SECRET = "private-delm-do-not-copy"
LEFT, RIGHT = "agent-1", "agent-2"
SOURCE, ITEM = "publication-7", "item-3"
A, B = f"src/{SECRET}.py", "src/second.py"
OUTCOMES = ("written", "no_write", "refused", "failed", "pending", "mismatch")


def _run(mode: str, repeat: int) -> Row:
    n = 2 if mode == "delm" else 4
    workers: list[Row] = []
    for i in range(1, n + 1):
        correct = i % 2 == 1
        grade = {"reward": int(correct), "missing_artifacts": [], "returncode": 0, "output": SECRET}
        workers.append({"actor": f"agent-{i}", "correct": correct, "grading": grade, "process_returncode": 0})
    workers[0]["timed_out"] = True
    if n == 4:
        workers[-1].pop("grading")
    key = "condition" if n == 2 else "mode"
    return {"case": "synthetic-task", "repeat": repeat, key: mode, "count": n, "workers": workers}


def _event(kind: str, actor: str, **data: Any) -> Row:
    return {"actor": actor, "kind": kind, "payload": data}


def _body() -> Row:
    return _event("body", LEFT, id=SOURCE, files=[{"path": A, "content": SECRET}, {"path": B, "content": SECRET}])


def _apply(decisions: Row, actor: str = RIGHT, token: str = SOURCE) -> Row:
    return _event("apply", actor, id=token, decisions=decisions, applied="conflict" not in decisions.values())


def _result(*files: str, actor: str = RIGHT, token: str = SOURCE, success: bool = True) -> Row:
    return _event("apply_result", actor, id=token, written=list(files), success=success)


def _save(path: Path, run: Row, events: list[Row]) -> None:
    assert len(events) <= 16
    path.mkdir(parents=True, exist_ok=True)
    rows = [{"sequence": n, **e} for n, e in enumerate(events, 1)]
    (path / "context-events.json").write_text(json.dumps(rows), encoding="utf-8")
    (path / "run.json").write_text(json.dumps(run), encoding="utf-8")


def _read(*paths: Path) -> Row:
    report = delm.build(list(paths))
    assert report["schema"] == "tidegauge.delm.v1" and len(report["runs"]) == len(paths)
    encoded = json.dumps(report)
    assert SECRET not in encoded and all(str(p) not in encoded for p in paths)
    for index, (path, run) in enumerate(zip(paths, report["runs"], strict=True), 1):
        assert run["position"] == index
        for name, digest in (("run.json", "run_sha256"), ("context-events.json", "events_sha256")):
            assert run[digest] == hashlib.sha256((path / name).read_bytes()).hexdigest()
    for counts in (report["peer"], *report["by_link"].values()):
        assert counts["applies"] == sum(counts[k] for k in OUTCOMES)
        assert counts["file_writes"] >= counts["written"]
    for k in ("applies", "file_writes", *OUTCOMES):
        assert report["peer"][k] == sum(report["by_link"][link][k] for link in ("direct", "item"))
        assert report["peer"][k] == sum(run["peer"][k] for run in report["runs"])
    return report


def _direct(path: Path, repeat: int) -> None:
    events = [_body(), _apply({A: "write", B: "conflict"}), _apply({A: "write", B: "write"}), _result(B, A),
              _apply({A: "unchanged", B: "kept"}), _result(), _apply({A: "write"}, LEFT), _result(A, actor=LEFT),
              _event("apply_error", RIGHT, id=SOURCE, error=SECRET)]
    _save(path, _run("delm", repeat), events)
    report = _read(path)
    run, = report["runs"]
    assert run["workers"] == {LEFT: True, RIGHT: False} and run["recipients"] == [RIGHT]
    assert run["apply_errors"] == report["apply_errors"] == 1 and not report["inspect"]
    refused, write, empty, own = run["applies"]
    assert refused["decisions"] == {"conflict": 1, "write": 1} and refused["result"] is None
    assert [a["outcome"] for a in run["applies"]] == ["refused", "written", "no_write", "written"]
    assert write["author"] == LEFT and write["recipient"] == RIGHT and write["written"] == 2
    assert (write["body"], write["seq"], write["result"]) == (1, 3, 4)
    assert empty["written"] == 0 and empty["decisions"] == {"unchanged": 1, "kept": 1}
    assert own["link"] == "self" and report["by_link"]["self"]["file_writes"] == 1
    assert run["peer"]["applies"] == 3 and run["peer"]["written"] == 1 and run["peer"]["file_writes"] == 2


def _concurrent(rng: Random, path: Path, mode: str, repeat: int) -> None:
    order = [RIGHT, "agent-3", "agent-4"]
    rng.shuffle(order)
    run = _run(mode, repeat)
    rng.shuffle(run["workers"])
    events = [_body(), *(_apply({A: "write"}, actor) for actor in order)]
    for step in range(4):
        _save(path, run, events)
        report = _read(path)
        row, = report["runs"]
        assert report["inspect"] is (step < 3)
        assert row["workers"] == {LEFT: True, RIGHT: False, "agent-3": True, "agent-4": None}
        assert row["peer"]["pending"] == 3 - step and row["peer"]["failed"] == int(step > 0)
        assert row["recipients"] == sorted(order[3 - step:2])
        assert row["peer"]["file_writes"] == max(0, step - 1)
        for index, apply in enumerate(row["applies"]):
            assert apply["recipient"] == order[index] and apply["author"] == LEFT and apply["link"] == "direct"
            assert apply["result"] == (7 - index if index >= 3 - step else None)
        if step < 3:
            events.append(_result(A, actor=order[2 - step], success=step > 0))


def _item(rng: Random, path: Path, repeat: int) -> None:
    done = _event("done", LEFT, item=ITEM, publication_id=SOURCE)
    listing = _event("attached", RIGHT, id=ITEM, files=[B, A])
    full = [done, _body(), listing]
    valid = [_apply({B: "unchanged"}, token=ITEM), _result(token=ITEM)]
    run = _run("delm", repeat)
    _save(path, run, full + valid)
    report = _read(path)
    assert not report["inspect"] and report["by_link"]["item"]["no_write"] == 1
    apply, = report["runs"][0]["applies"]
    assert apply["link"] == "item" and apply["author"] == LEFT and apply["body"] == 2
    assert (apply["done"], apply["attached"]) == (1, 3)
    assert apply["seq"] == 4 and apply["result"] == 5 and apply["written"] == 0
    interleaved = [_apply({A: "write"}), _apply({B: "write"}, token=ITEM), _result(B, token=ITEM), _result(A)]
    _save(path, run, full + interleaved)
    report = _read(path)
    first, second = report["runs"][0]["applies"]
    assert first["result"] == 7 and second["result"] == 6 and second["link"] == "item"
    assert report["peer"]["written"] == 2 and report["runs"][0]["recipients"] == [RIGHT]
    wrong = _event("attached", RIGHT, id=ITEM, files=[B])
    faults = [[], [done, _body()], [done, done, _body(), listing], [done, listing, _body()],
              [_body(), done, listing], [dict(done, actor=RIGHT), _body(), listing],
              [done, _body(), dict(listing, actor=LEFT)], [done, _body(), wrong]]
    for prefix in rng.sample(faults, len(faults)):
        _save(path, run, [*prefix, _apply({A: "write"}, token=ITEM), _result(A, token=ITEM)])
        result = _read(path)
        assert result["inspect"] and result["by_link"]["unknown"]["applies"] == 1
        assert result["runs"][0]["recipients"] == [] and result["peer"]["applies"] == 0
        unknown, = result["runs"][0]["applies"]
        assert unknown["author"] is unknown["body"] is None and unknown["link"] == "unknown"
    _cli([path], result, as_json=True)
    _save(path, run, full + valid)


def _cli(paths: list[Path], report: Row, as_json: bool) -> None:
    parser = argparse.ArgumentParser()
    delm.configure(parser)
    argv = [str(p) for p in paths] + ["--strict"] + (["--json"] if as_json else [])
    output = StringIO()
    with redirect_stdout(output):
        assert delm.run(parser.parse_args(argv)) == int(report["inspect"])
    rendered = output.getvalue()
    assert SECRET not in rendered and all(str(path) not in rendered for path in paths)
    if as_json:
        assert json.loads(rendered) == report
    else:
        assert "Peer total" in rendered and report["limitation"] in rendered


def _outcomes(rng: Random, root: Path, repeat: int) -> None:
    run = _run("delm", repeat)
    prefix = [_body(), _apply({A: "write"})]
    endings = [([], "pending"), ([_result(B)], "mismatch"), ([_result()], "mismatch"), ([_result(A)], "written")]
    for ending, expected in rng.sample(endings, len(endings)):
        _save(root, run, prefix + ending)
        report = _read(root)
        _cli([root], report, as_json=True)
        assert report["inspect"] is (expected != "written")
        assert report["peer"][expected] == 1 and report["peer"]["file_writes"] == int(expected == "written")
        assert report["runs"][0]["recipients"] == ([RIGHT] if expected == "written" else [])


def _run_boundaries(root: Path, first: int, second: int) -> None:
    left, right = root / "earlier", root / "later"
    request = [_apply({A: "write"}), _result(A)]
    _save(left, _run("delm", first), [_body()])
    _save(right, _run("delm", second), [*request, _body()])
    report = _read(left, right)
    assert report["inspect"] and report["peer"]["applies"] == 0
    assert report["by_link"]["unknown"]["written"] == 1
    assert all(not row["recipients"] for row in report["runs"])
    _save(left, _run("delm", first), [_body(), request[0]])
    _save(right, _run("delm", second), [request[1]])
    _reject(left, right)


def _reject(*paths: Path) -> None:
    try:
        delm.build(list(paths))
    except ValueError as error:
        assert SECRET not in str(error) and all(str(p) not in str(error) for p in paths)
    else:
        raise AssertionError("invalid DeLM evidence accepted")


def _faults(rng: Random, root: Path, repeat: int) -> None:
    run = _run("delm", repeat)
    body, apply, result = _body(), _apply({A: "write"}), _result(A)
    good = [body, apply, result]
    malformed = [[result], [body, body], [body, apply, apply], [*good, result], [body, _apply({A: "conflict"}), result],
                 [body, apply, _result(A, actor=LEFT)], [body, apply, _result(A, token=ITEM)],
                 [dict(body, sequence=True)], [body, dict(apply, sequence=3)], [body, apply, _result(A, A)],
                 [body, _apply({A: SECRET})], [body, _apply({SECRET: "write"})],
                 [body, _apply({A: "write"}, "agent-3")], [body, apply, _event("apply_result", RIGHT, id=SOURCE, written=[])]]
    malformed.extend([[_event("body", LEFT, id=SOURCE, files=[{"path": A}, {"path": A}])],
                      [body, _event("apply", RIGHT, id=SOURCE, decisions={A: "conflict"}, applied=True)],
                      [body, apply, _event("apply_result", RIGHT, id=SOURCE, written=[A], success=1)]])
    for bad in rng.sample(malformed, len(malformed)):
        _save(root, run, bad)
        _reject(root)
    one, two = run["workers"]
    broken = [dict(run, count=True), dict(run, workers=[one, one]), dict(run, workers=[two]),
              dict(run, workers=[one, dict(two, correct=1)]), dict(run, workers=[one, dict(two, correct=True)]),
              dict(run, workers=[one, dict(two, actor="agent-3")]), dict(run, condition="unrecognized")]
    for record in rng.sample(broken, len(broken)):
        _save(root, record, good)
        _reject(root)
    _save(root, run, good)
    clone = root.parent / "copy"
    _save(clone, run, good)
    _reject(root, root)
    _reject(root, clone)
    _save(clone, run, [body])
    _reject(root, clone)
    _reject(root, root / "missing")
    _reject()
    for name in ("run.json", "context-events.json"):
        _save(root, run, good)
        for raw in (b"", b"{", b"\xff", b'{"workers":[],"workers":[]}'):
            (root / name).write_bytes(raw)
            _reject(root)


def run_checks(seed: int, root: Path) -> None:
    assert 0 <= seed < 2**64 and root.is_dir()
    rng = Random(f"{seed}:delm")
    folder = root / f"delm-{seed}"
    direct, item = folder / SECRET, folder / "item"
    first, second, third = rng.sample([1, 2, 3], 3)
    _direct(direct, first)
    _item(rng, item, second)
    _outcomes(rng, folder / "outcomes", third)
    _run_boundaries(folder / "boundary", first, second)
    _faults(rng, folder / "invalid", third)
    for mode in ("delm-n4", "delm-n4-claude"):
        _concurrent(rng, folder / mode, mode, third)
    report = _read(direct, item)
    _cli([direct, item], report, as_json=False)
    assert report["peer"]["applies"] == 4 and report["peer"]["no_write"] == 2
    assert report["peer"]["file_writes"] == 2 and report["by_link"]["direct"]["refused"] == 1
