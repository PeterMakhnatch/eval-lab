from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from muster import cli, events, load, regrade
from muster.sim_fixture import Run

KEY = "sim-world-hmac-key"
SEATS = ("p1", "p2", "p3")
KINDS = ("open", "msg", "msgs", "claim", "rules")


def _events(rng: Random, count: int) -> list[dict[str, Any]]:
    assert 2 <= count <= 64
    return [
        {
            "seq": index,
            "t": round(1000.0 + index * rng.uniform(0.1, 2.0), 3),
            "seat": rng.choice(SEATS),
            "kind": rng.choice(KINDS),
            "method": rng.choice(("GET", "POST")),
            "ok": rng.random() < 0.8,
            "status": rng.choice((200, 400, 404, 409)),
            "request": {"box": rng.randrange(30)} if rng.random() < 0.5 else None,
            "response": {"id": index, "text": f"note-{rng.randrange(999)}", "unicode": "\u00e9\u2713"},
        }
        for index in range(1, count + 1)
    ]


def _lines(rows: list[dict], *, ensure_ascii: bool = False) -> list[str]:
    assert len(rows) <= 64
    return [json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, allow_nan=False) for row in rows]


def _reference_chain(rows: list[dict], key: str | None, *, ensure_ascii: bool = False) -> list[dict]:
    assert len(rows) <= 64
    previous, sealed = "0" * 64, []
    for event in rows:
        row = {k: v for k, v in event.items() if k not in ("entry_hash", "hmac")}
        row["prev_hash"] = previous
        body = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii, allow_nan=False)
        previous = hashlib.sha256(body.encode("utf-8")).hexdigest()
        row["entry_hash"] = previous
        if key:
            row["hmac"] = hmac.digest(key.encode("utf-8"), previous.encode("ascii"), "sha256").hex()
        sealed.append(row)
    return sealed


def _check_chain_oracle(run: Run, rows: list[dict], path: Path) -> None:
    assert 2 <= len(rows) <= 64
    permuted = [json.loads(line, object_pairs_hook=lambda pairs: dict(reversed(pairs))) for line in _lines(rows)]
    assert rows == permuted and list(rows[0]) != list(permuted[0])
    assert list(rows[0]["response"]) != list(permuted[0]["response"])
    reverse = [dict(row, seq=index) for index, row in enumerate(reversed(rows), 1)]
    for escaped in (False, True):
        prior = _reference_chain(rows, KEY + "-old", ensure_ascii=not escaped)
        for key in (None, KEY):
            oracle = _reference_chain(rows, key, ensure_ascii=escaped)
            reordered = _reference_chain(reverse, key, ensure_ascii=escaped)
            for label, source, expected, wire_ascii in (
                ("original", rows, oracle, escaped), ("permuted", permuted, oracle, escaped),
                ("reseal", prior, oracle, not escaped), ("reordered", reverse, reordered, escaped),
            ):
                actual = events.chain(source, key, ensure_ascii=escaped)
                wire = _lines(actual, ensure_ascii=wire_ascii)
                step = f"chain/oracle/{label}/ascii={escaped}/signed={key is not None}"
                run.require(step, "serialized-rows-match-reference", wire == _lines(expected, ensure_ascii=wire_ascii))
                result = _verify(path, wire, key, expected[-1]["entry_hash"])
                run.require(step, "log-verifies-against-reference-head", result == (True, None), str(result))
                if label == "original":
                    status = regrade.check_event_chain("\n".join(wire), key, expected[-1]["entry_hash"])
                    run.require(step, "text-verifier-counts-every-event", status == (True, None, len(rows)))
                if label == "reordered":
                    result = regrade.verify_event_chain(path, key, expected_head=oracle[-1]["entry_hash"])
                    run.require(step, "new-event-order-rejects-original-head", not result[0], str(result))


def _verify(
    path: Path, lines: list[str], key: str | None = None, head: str | None = None
) -> tuple[bool, str | None]:
    path.write_bytes(("".join(line + "\n" for line in lines)).encode("utf-8"))
    return regrade.verify_event_chain(path, key, expected_head=head)


def _mutate(rng: Random, lines: list[str]) -> list[str]:
    index = rng.randrange(len(lines))
    line = lines[index]
    position = rng.randrange(len(line))
    replacement = rng.choice([c for c in "abcdef0123456789xyz{}[]:," if c != line[position]])
    return [
        *lines[:index],
        line[:position] + replacement + line[position + 1 :],
        *lines[index + 1 :],
    ]


def check_chain(run: Run, rng: Random, root: Path) -> None:
    replay_rng = Random(0)
    replay_rng.setstate(rng.getstate())
    with TemporaryDirectory(dir=root) as directory:
        path = Path(directory) / "chain-events.jsonl"
        plain = _events(rng, rng.randint(3, 24))
        original = _check_seals(run, rng, path, plain)
        _check_chain_oracle(run, plain, path)
    with TemporaryDirectory(dir=root) as replay_dir:
        other = Path(replay_dir) / "chain-events.jsonl"
        replay = _events(replay_rng, replay_rng.randint(3, 24))
        result = _verify(other, _lines(events.chain(replay, KEY)), KEY)
        run.require("chain/replay", "fresh-scratch-replay-is-byte-identical", result == (True, None) and other.read_bytes() == original)
    run.require("chain/teardown", "both-scratch-directories-removed", not path.parent.exists() and not other.parent.exists())


def _check_seals(run: Run, rng: Random, path: Path, plain: list[dict]) -> bytes:
    run.require("chain/v1", "legacy-log-is-accepted", _verify(path, _lines(plain)) == (True, None))
    run.require(
        "chain/v1",
        "legacy-log-has-no-chain-status",
        regrade.check_event_chain("\n".join(_lines(plain)))[0] is None,
    )
    sealed = events.chain(plain)
    signed = events.chain(plain, KEY)
    lines, signed_lines = _lines(sealed), _lines(signed)
    run.require("chain/v2", "clean-chain-verifies", _verify(path, lines) == (True, None))
    run.require(
        "chain/v2", "clean-signed-chain-verifies", _verify(path, signed_lines, KEY) == (True, None)
    )
    original = path.read_bytes()
    ok, problem = _verify(path, signed_lines, KEY + "x")
    run.require(
        "chain/hmac", "wrong-key-is-rejected", not ok and "hmac" in (problem or ""), str(problem)
    )
    ok, _ = _verify(path, lines, KEY)
    run.require("chain/hmac", "missing-hmac-is-rejected-when-key-given", not ok)
    _check_unicode_separators(run, path)
    _tamper(run, rng, path, sealed, signed)
    return original


def _check_unicode_separators(run: Run, path: Path) -> None:
    sample = "line\u2028sep\u2029para\u0085nel"
    rows = [
        {"seq": 1, "t": 1.0, "seat": "p1", "kind": "msg", "response": {"text": sample}},
        {"seq": 2, "t": 2.0, "seat": "p2", "kind": "msgs", "response": {"text": "ok"}},
    ]
    signed_lines = _lines(events.chain(rows, KEY))
    for ending, tag in (("\n", "lf"), ("\r\n", "crlf")):
        path.write_bytes(("".join(line + ending for line in signed_lines)).encode("utf-8"))
        ok, problem = regrade.verify_event_chain(path, KEY)
        parsed, error = load.read_events(path)
        run.require(
            "chain/u2028",
            f"unicode-separators-preserved-{tag}",
            ok
            and problem is None
            and error is None
            and parsed is not None
            and len(parsed) == 2
            and parsed[0]["response"]["text"] == sample,
            f"verify={(ok, problem)} load={error}",
        )


def _tamper(run: Run, rng: Random, path: Path, sealed: list[dict], signed: list[dict]) -> None:
    index = rng.randrange(len(sealed))
    changed = [dict(row) for row in sealed]
    changed[index]["response"] = {"text": "forged"}
    ok, problem = _verify(path, _lines(changed))
    run.require(
        "chain/tamper",
        "changed-payload-is-flagged-at-its-line",
        not ok and (problem or "").startswith(f"line {index + 1} "),
        str(problem),
    )
    resealed = [dict(row) for row in signed]
    resealed[index]["response"] = {"text": "forged"}
    resealed[index]["entry_hash"] = events.entry_hash(resealed[index])
    ok, _ = _verify(path, _lines(resealed), KEY)
    run.require("chain/tamper", "rehashed-forgery-fails-hmac", not ok)
    middle = rng.randrange(len(sealed) - 1)
    ok, problem = _verify(path, _lines([*sealed[:middle], *sealed[middle + 1 :]]))
    run.require(
        "chain/delete",
        "deleted-line-is-flagged",
        not ok and (problem or "").startswith(f"line {middle + 1} "),
        str(problem),
    )
    swapped = list(sealed)
    swapped[middle], swapped[middle + 1] = swapped[middle + 1], swapped[middle]
    ok, _ = _verify(path, _lines(swapped))
    run.require("chain/reorder", "swapped-lines-are-flagged", not ok)
    head = sealed[-1]["entry_hash"]
    run.require(
        "chain/truncate",
        "tail-cut-without-anchor-is-a-valid-prefix",
        _verify(path, _lines(sealed[:-1])) == (True, None),
    )
    ok, _ = _verify(path, _lines(sealed[:-1]), head=head)
    run.require("chain/truncate", "tail-cut-is-flagged-against-recorded-head", not ok)
    lines = _lines(sealed)
    torn = [*lines[:-1], lines[-1][: rng.randrange(1, len(lines[-1]))]]
    ok, problem = _verify(path, torn)
    run.require("chain/truncate", "torn-last-line-is-flagged", not ok, str(problem))
    for _ in range(4):
        ok, problem = _verify(path, _mutate(rng, _lines(signed)), KEY)
        run.require("chain/mutate", "any-one-byte-change-is-flagged", not ok, str(problem))
    path.write_bytes(b"\xff\n")
    run.require(
        "chain/encoding", "non-utf8-log-is-flagged", not regrade.verify_event_chain(path)[0]
    )
    stripped = [
        {k: v for k, v in row.items() if k not in ("prev_hash", "entry_hash", "hmac")}
        for row in signed
    ]
    ok_key, _ = _verify(path, _lines(stripped), KEY)
    ok_head, _ = _verify(path, _lines(stripped), head=head)
    ok_empty_key, _ = _verify(path, [], KEY)
    ok_empty_head, _ = _verify(path, [], head=head)
    run.require(
        "chain/downgrade",
        "stripped-or-empty-log-fails-when-key-or-head-expected",
        not ok_key and not ok_head and not ok_empty_key and not ok_empty_head,
    )


def _check_rt3b_json_and_events(run: Run, root: Path) -> None:
    bad_json_ok = False
    try:
        regrade.parse_strict_json('{"x": 1e400}')
    except ValueError:
        bad_json_ok = True
    inf_path = root / "inf-events.jsonl"
    inf_path.write_text('{"seq": 1, "t": 1e400, "seat": "p1", "kind": "rules"}\n', encoding="utf-8")
    _, inf_err = load.read_events(inf_path)
    run.require("rt3b/inf-json", "non-finite-float-rejected", bad_json_ok and inf_err is not None)
    huge_rows = [
        {"seq": 1, "t": 10**400, "seat": "p1", "kind": "msg", "method": "POST", "ok": True, "response": {"id": 1}},
        {"seq": 2, "t": 1.0, "seat": "p2", "kind": "msgs", "method": "GET", "ok": True, "response": {"messages": [{"id": 1}]}},
    ]
    summary = events.summarize(huge_rows)
    kind_rejected = False
    try:
        events.summarize([{"seq": 1, "t": 1.0, "seat": "p1", "kind": 123}])
    except ValueError:
        kind_rejected = True
    run.require(
        "rt3b/events-summarize",
        "huge-lag-bounded-and-non-string-kind-rejected",
        summary["message_pairs"] == 1 and summary["never_fetched"] == 0 and summary["fetch_lag_median"] is None and kind_rejected,
    )


def _check_rt3b_exit_and_deep_clone(run: Run, root: Path) -> None:
    ex_dir = root / "exit-checks"
    ex_dir.mkdir(parents=True, exist_ok=True)
    for tag, raw, expect_ok in (
        ("sup", "²\n", False),
        ("under", "0_0\n", False),
        ("long", ("1" * 25) + "\n", False),
        ("plus0", "+0\n", True),
        ("zerozero", "00\n", True),
    ):
        p = ex_dir / f"{tag}.txt"
        p.write_text(raw, encoding="utf-8")
        res = load.inspect_exit_code(p)
        run.require(
            f"rt3b/exit-{tag}",
            "ascii-exit-code-validation",
            (res is None) == expect_ok,
            f"got={res}",
        )
    outside = root / "outside-agent"
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "exit_code.txt").write_text("0\n", encoding="utf-8")
    sym_agent = ex_dir / "seats" / "p1" / "agent"
    sym_agent.parent.mkdir(parents=True, exist_ok=True)
    sym_agent.symlink_to(outside, target_is_directory=True)
    sym_err = load.inspect_exit_code(sym_agent / "exit_code.txt")
    run.require(
        "rt3b/exit-sym-ancestor",
        "symlinked-agent-dir-rejected",
        sym_err is not None and "symlink" in sym_err,
        f"got={sym_err}",
    )
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(450):
        deep = {"n": deep}
    cloned = regrade.clone_json(deep)
    rewards, err = regrade.replay(lambda _rows, inst: {"r": int(isinstance(inst, dict))}, [], deep)
    run.require(
        "rt3b/deep-clone",
        "no-recursion-error-on-450-nested-json",
        isinstance(cloned, dict) and rewards.get("r") == 1.0 and err is None,
        f"rewards={rewards} err={err}",
    )


def _check_rt3b_task_isolation_and_cli(run: Run, root: Path) -> None:
    iso = root / "iso-tasks"
    for name, val in (("t1", 111), ("t2", 222)):
        tdir = iso / name
        wdir = tdir / "environment" / "world"
        vdir = tdir / "tests"
        wdir.mkdir(parents=True, exist_ok=True)
        vdir.mkdir(parents=True, exist_ok=True)
        (wdir / "__init__.py").write_text("", encoding="utf-8")
        (wdir / "instance.json").write_text("{}", encoding="utf-8")
        (wdir / "helper.py").write_text(f"VAL = {val}\n", encoding="utf-8")
        (vdir / "verify.py").write_text(
            "from helper import VAL\ndef score(rows, inst):\n    return {'reward': float(VAL)}\n",
            encoding="utf-8",
        )
    sc1, _, err1 = regrade.load_score(iso / "t1")
    sc2, _, err2 = regrade.load_score(iso / "t2")
    s1 = sc1([], {})["reward"] if sc1 is not None else None
    s2 = sc2([], {})["reward"] if sc2 is not None else None
    run.require(
        "rt3b/sys-modules",
        "task-world-modules-isolated",
        err1 is None and err2 is None and s1 == 111.0 and s2 == 222.0,
        f"{s1},{s2} errs={(err1, err2)}",
    )
    bad_trial = root / "bad-corrupt-root" / "corrupt-r"
    bad_trial.mkdir(parents=True)
    (bad_trial / "result.json").write_text("{corrupt", encoding="utf-8")
    sym_trial = root / "bad-sym-root" / "sym-verifier"
    sym_trial.mkdir(parents=True)
    real_v = root / "real-verifier"
    real_v.mkdir()
    (real_v / "events.jsonl").write_text('{"seq":1,"kind":"rules"}\n', encoding="utf-8")
    (sym_trial / "verifier").symlink_to(real_v, target_is_directory=True)
    result = {"trial_name": "sym-verifier", "task_name": "t1", "verifier_result": {"rewards": {"reward": 111}},
              "seat_results": [{"seat": "p1", "under_test": True, "agent_info": {"name": "oracle"}}]}
    (sym_trial / "result.json").write_text(json.dumps(result), encoding="utf-8")
    for trial, status in ((bad_trial, "corrupt-trial"), (sym_trial, "corrupt-log")):
        before = _snapshot(root)
        rc, stdout, stderr = _capture_cli(["regrade", str(trial), "--task-root", str(iso), "--json"])
        report = json.loads(stdout) if stdout else {}
        run.require(f"regrade/{trial.name}", "corruption-exits-one-and-is-reported",
                    rc == 1 and not stderr and report.get("counts") == {status: 1})
        run.require(f"regrade/{trial.name}", "refusal-preserves-tree", before == _snapshot(root))
    _check_reports(run, root, iso)


def _check_invalid_rows(run: Run, path: Path) -> None:
    row = {"seq": 1, "kind": "read", "request": {"n": 1}}
    signed = _reference_chain([row], KEY)[0]
    valid = _lines([signed])[0]
    for tag, token in (("nan", "NaN"), ("inf", "Infinity"), ("neg-inf", "-Infinity"), ("overflow", "1e400")):
        bad = valid.replace('"n":1', f'"n":{token}')
        _reject_row(run, path, tag, bad, invalid_event=True)
    for tag, bad in (("duplicate-member", valid.replace('"seq":1', '"seq":2,"seq":1')),
                     ("duplicate-nested", valid.replace('"n":1', '"n":0,"n":1')),
                     ("torn", valid[:-1]), ("non-object", "[]")):
        _reject_row(run, path, tag, bad, invalid_event=True)
    for tag, body in (("bool-seq", dict(row, seq=True)), ("float-seq", dict(row, seq=1.0)),
                      ("out-of-order", dict(row, seq=2)), ("missing-seq", {"kind": "read"})):
        bad = _lines(_reference_chain([body], KEY))[0]
        _reject_row(run, path, tag, bad, invalid_event=True)
    for field in ("prev_hash", "entry_hash", "hmac"):
        _reject_row(run, path, "missing-" + field, _lines([{k: v for k, v in signed.items() if k != field}])[0])
    for tag, signature in (("boolean", True), ("short", "0"), ("non-ascii", "é" * 64)):
        _reject_row(run, path, "hmac-" + tag, _lines([{**signed, "hmac": signature}])[0])
    path.write_text('{"seq":1}\n', encoding="utf-8")
    parsed, error = load.read_events(path)
    run.require("chain/invalid/missing-kind", "loader-refuses-invalid-event", parsed is None and bool(error))


def _reject_row(run: Run, path: Path, tag: str, line: str, *, invalid_event: bool = False) -> None:
    step = f"chain/invalid/{tag}"
    path.write_text(line + "\n", encoding="utf-8")
    if invalid_event:
        parsed, error = load.read_events(path)
        run.require(step, "loader-refuses-invalid-event", parsed is None and bool(error), str(error))
    try:
        ok, problem = regrade.verify_event_chain(path, KEY)
    except (TypeError, ValueError) as exc:
        run.require(step, "verifier-returns-rejection-with-diagnostic", False, type(exc).__name__ + ": " + str(exc))
    else:
        run.require(step, "verifier-returns-rejection-with-diagnostic", not ok and bool(problem), str(problem))


def _snapshot(root: Path) -> dict:
    state: dict = {}
    pending = [root]
    for _ in range(128):
        if not pending:
            break
        path = pending.pop()
        info = path.lstat()
        payload: bytes | str | None = None
        if stat.S_ISLNK(info.st_mode):
            payload = os.readlink(path)
        elif stat.S_ISDIR(info.st_mode):
            for child in islice(path.iterdir(), 129):
                pending.append(child)
                assert len(pending) + len(state) < 128
        else:
            assert stat.S_ISREG(info.st_mode) and info.st_size <= 65536
            payload = path.read_bytes()
        state[path.relative_to(root)] = (info.st_mode, info.st_ino, info.st_mtime_ns, payload)
    assert not pending
    return state


def _capture_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _compare_report(run: Run, root: Path, target: Path, iso: Path, tag: str,
                    key: str, rows: list[dict] | None, code: int) -> None:
    step = f"regrade-cli/{tag}"
    argv = ["regrade", str(target), "--task-root", str(iso), "--hmac-key-env", "MUSTER_SIM_REPORT_KEY", "--json"]
    before = _snapshot(root)
    with patch.dict(os.environ, {"MUSTER_SIM_REPORT_KEY": key}):
        first = _capture_cli(argv)
        run.require(step, "report-read-only-first", before == _snapshot(root))
        second = _capture_cli(argv)
    run.require(step, "report-cli-deterministic-read-only", before == _snapshot(root) and first == second)
    actual = json.loads(first[1]) if first[1] else None
    if rows is None:
        counts = actual.get("counts") if actual is not None else None
        ok = (first[0] == 1 and counts == {"corrupt-trial": 1}) or (first[0] == 3 and actual is None and bool(first[2]))
        run.require(step, "duplicate-reward-keys-refused", ok, f"exit={first[0]}, counts={counts}")
        return
    counts = {status: sum(row["status"] == status for row in rows) for status in {row["status"] for row in rows}}
    expected = {"directory": str(target), "trials": len(rows), "counts": counts, "rows": rows,
                "trials_with_late_actions": sum(bool(row["late_actions"]) for row in rows),
                "chain_checked": sum("chain_ok" in row for row in rows), "chain_failures": sum(row.get("chain_ok") is False for row in rows)}
    run.require(step, "independent-full-report-and-exit", actual == expected and first[0] == code and not first[2],
                f"exit={first[0]} expected={code}, differing fields={[k for k in expected if (actual or {}).get(k) != expected[k]]}")


def _check_reports(run: Run, root: Path, iso: Path) -> None:
    world, tests = iso / "report-task/environment/world", iso / "report-task/tests"
    world.mkdir(parents=True)
    tests.mkdir()
    (world / "instance.json").write_text('{"base": 1}', encoding="utf-8")
    (tests / "verify.py").write_text(
        'def score(rows, inst):\n    return {"reward": inst["base"]+sum(e["kind"]=="open" and e["ok"] for e in rows), "extra": 1}\n', encoding="utf-8")
    job, expected_rows = root / "report-job", []
    actions = [("open", True, False), ("open", False, False), ("open", True, True),
               ("open", True, False), ("admin.close", True, False), ("msg", True, False)]
    events_rows = [{"seq": i, "t": float(i), "seat": "p1" if kind != "admin.close" else None,
                    "kind": kind, "ok": ok, "response": {"played": played}}
                   for i, (kind, ok, played) in enumerate(actions, 1)]
    for name, name_task, recorded, replayed in (("b", "report-task", {"reward": 2, "stale": 7}, {"reward": 4, "extra": 1}),
                                                ("a", "t1", {"reward": 111}, {"reward": 111})):
        trial = job / name
        (trial / "verifier").mkdir(parents=True)
        record = {"trial_name": name, "task_name": name_task, "verifier_result": {"rewards": recorded},
                  "seat_results": [{"seat": "p1", "under_test": True, "agent_info": {"name": "oracle"}}]}
        (trial / "result.json").write_text(json.dumps(record), encoding="utf-8")
        graded = _reference_chain(events_rows[:1] if name == "a" else events_rows, KEY)
        (trial / "verifier" / "events.jsonl").write_text("\n".join(_lines(graded)) + "\n", encoding="utf-8")
        differ, late = {}, []
        if name == "b":
            (trial / "artifacts").mkdir()
            (trial / "artifacts" / "events.jsonl").write_text(_lines(graded)[0] + "\n", encoding="utf-8")
            differ, late = {"reward": [2, 4], "stale": [7, None], "extra": [None, 1]}, [{"seq": 4, "seat": "p1", "kind": "open"}]
        expected_rows.insert(0, {"trial": name, "trial_dir": str(trial.resolve()), "task": name_task, "roster": "p1=oracle",
                                 "chain_ok": True, "chain_hmac_checked": True, "status": "mismatch" if differ else "match",
                                 "differences": differ, "late_actions": late, "log": "graded", "replayed": replayed})
    _compare_report(run, root, job, iso, "mixed", KEY, expected_rows, 1)
    a, match = job / "a", expected_rows[0]
    _compare_report(run, root, a, iso, "match", KEY, [match], 0)
    wrong = match | {"chain_ok": False, "chain_problem": "line 1 has no valid hmac for the key"}
    _compare_report(run, root, a, iso, "wrong-key", KEY + "-wrong", [wrong], 1)
    result, log = a / "result.json", a / "verifier" / "events.jsonl"
    original = result.read_text(encoding="utf-8")
    record = json.loads(original)
    for tag, rewards in (("missing", None), ("bool", {"reward": True}), ("nonfinite", {"reward": float("nan"), "inf": float("inf")})):
        value = record | {"verifier_result": {} if rewards is None else {"rewards": rewards}}
        result.write_text(json.dumps(value), encoding="utf-8")
        _compare_report(run, root, a, iso, tag, KEY, [match | {"status": "no-recorded-reward"}], 3)
    result.write_text("[]", encoding="utf-8")
    corrupt = {"trial": "a", "trial_dir": str(a.resolve()), "task": None, "roster": None, "status": "corrupt-trial",
               "reason": "result.json is not a trial result", "differences": {}, "late_actions": []}
    _compare_report(run, root, a, iso, "malformed-result", KEY, [corrupt], 1)
    result.write_text(original.replace('"reward": 111', '"reward": 0, "reward": 111', 1), encoding="utf-8")
    _compare_report(run, root, a, iso, "duplicate-result", KEY, None, 1)
    result.write_text(original, encoding="utf-8")
    outside = log.rename(root / "report-external.jsonl")
    log.symlink_to(outside.resolve())
    problem = "events.jsonl is not a regular file"
    refused = {key: value for key, value in match.items() if key != "replayed"} | {
        "chain_ok": False, "chain_problem": problem, "graded_log_problem": problem, "reason": problem,
        "log": None, "status": "corrupt-log"}
    _compare_report(run, root, a, iso, "symlinked-log", KEY, [refused], 1)


def _check_linked_input(run: Run, root: Path) -> None:
    target = root / "real-verifier" / "events.jsonl"
    link = root / "linked-events.jsonl"
    link.symlink_to(target)
    before = _snapshot(root)
    ok, reason = regrade.verify_event_chain(link)
    parsed, error = load.read_events(link)
    run.require("chain/symlink-file", "readers-refuse-linked-regular-file",
                not ok and bool(reason) and parsed is None and bool(error) and target.is_file())
    run.require("chain/symlink-file", "refusal-leaves-link-and-target-intact", before == _snapshot(root))


def _check_refused(run: Run, root: Path) -> None:
    var = "MUSTER_SIM_CHAIN_REFUSAL_KEY"
    before = _snapshot(root)
    with patch.dict(os.environ, {var: "", "WORLD_HMAC_KEY": "simulation-sentinel"}):
        rc, out, err = _capture_cli(["regrade", str(root), "--json", "--hmac-key-env", var])
        step = "regrade/refused/missing-key"
        run.require(step, "refusal-exits-three-without-report", rc == 3 and not out and var in err)
        calls = 0

        def score(rows: list[dict], inst: dict) -> dict:
            nonlocal calls
            calls += 1
            return {"reward": 1.0}

        instance = {"nested": [1]}
        result = regrade.regrade_trial({"reward": 1.0}, None, None, score, instance, hmac_key=KEY)
        run.require("regrade/refused/no-log", "no-log-never-calls-scorer",
                    calls == 0 and result == {"status": "no-log", "log": None, "differences": {}, "late_actions": []})
        run.require("regrade/refused/no-log", "instance-and-hmac-environment-unchanged",
                    instance == {"nested": [1]} and os.environ.get("WORLD_HMAC_KEY") == "simulation-sentinel")
    run.require(step, "refusals-leave-input-tree-intact", _snapshot(root) == before)


def check_rt3b_hardening(run: Run, root: Path) -> None:
    with TemporaryDirectory(dir=root) as directory:
        scratch = Path(directory)
        _check_rt3b_json_and_events(run, scratch)
        _check_rt3b_exit_and_deep_clone(run, scratch)
        _check_invalid_rows(run, scratch / "invalid.jsonl")
        _check_rt3b_task_isolation_and_cli(run, scratch)
        _check_linked_input(run, scratch)
        _check_refused(run, scratch)
    run.require("regrade/teardown", "scratch-removed", not scratch.exists())
