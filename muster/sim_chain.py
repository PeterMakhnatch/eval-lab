from __future__ import annotations

import json
from pathlib import Path
from random import Random
from typing import Any

from muster import events, load, regrade
from muster.commands.regrade import exit_status as regrade_exit
from muster.commands.regrade import report as regrade_report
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
            "response": {"text": f"note-{rng.randrange(999)}", "unicode": "\u00e9\u2713"},
        }
        for index in range(1, count + 1)
    ]


def _lines(rows: list[dict[str, Any]]) -> list[str]:
    lines = []
    for row in rows:
        line = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert json.loads(line) == row
        lines.append(line)
    return lines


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
    path = root / "chain-events.jsonl"
    plain = _events(rng, rng.randint(3, 24))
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
    run.require(
        "chain/v2",
        "kit-rows-are-canonical",
        all(
            line
            == json.dumps(
                json.loads(line), sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            for line in signed_lines
        ),
    )
    ok, problem = _verify(path, signed_lines, KEY + "x")
    run.require(
        "chain/hmac", "wrong-key-is-rejected", not ok and "hmac" in (problem or ""), str(problem)
    )
    ok, _ = _verify(path, lines, KEY)
    run.require("chain/hmac", "missing-hmac-is-rejected-when-key-given", not ok)
    _check_unicode_separators(run, path)
    _tamper(run, rng, path, sealed, signed)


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
    ascii_rows = events.chain(
        [
            {"seq": 1, "t": 1.0, "seat": "p1", "kind": "msg", "response": {"text": "caf\u00e9"}},
            {"seq": 2, "t": 2.0, "seat": "p2", "kind": "rules", "response": {"text": "ok\u2713"}},
        ],
        KEY,
        ensure_ascii=True,
    )
    ascii_text = "".join(
        json.dumps(r, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        for r in ascii_rows
    )
    ascii_path = root / "ascii-chain.jsonl"
    ascii_path.write_text(ascii_text, encoding="utf-8")
    ok_file, prob_file = regrade.verify_event_chain(ascii_path, KEY)
    status_str, prob_str, count_str = regrade.check_event_chain(ascii_text, hmac_key=KEY)
    run.require(
        "rt3b/ascii-chain",
        "ensure-ascii-true-hash-verifies",
        ok_file and prob_file is None and status_str is True and prob_str is None and count_str == 2,
        f"file={(ok_file, prob_file)} text={(status_str, prob_str, count_str)}",
    )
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
        {"seq": 1, "t": 10**400, "seat": "p1", "kind": "msg", "response": {"id": 1}},
        {"seq": 2, "t": 1.0, "seat": "p2", "kind": "msgs", "response": {"messages": [{"id": 1, "from": "p1"}]}},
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
        isinstance(summary, dict) and kind_rejected,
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
    bad_root = root / "bad-corrupt-root"
    bad_trial = bad_root / "corrupt-r"
    (bad_trial / "verifier").mkdir(parents=True, exist_ok=True)
    (bad_trial / "result.json").write_text("{corrupt", encoding="utf-8")
    rep_corrupt = regrade_report(bad_root, iso)
    code_corrupt = regrade_exit(rep_corrupt["counts"])
    rows_corrupt = rep_corrupt["rows"]
    sym_root = root / "bad-sym-root"
    sym_trial = sym_root / "sym-verifier"
    sym_trial.mkdir(parents=True, exist_ok=True)
    real_v = root / "real-verifier"
    real_v.mkdir(parents=True, exist_ok=True)
    (real_v / "events.jsonl").write_text('{"seq": 1, "t": 1.0, "seat": "p1", "kind": "rules"}\n', encoding="utf-8")
    (sym_trial / "verifier").symlink_to(real_v, target_is_directory=True)
    (sym_trial / "result.json").write_text(
        json.dumps(
            {
                "trial_name": "sym-verifier",
                "task_name": "t1",
                "seat_results": [{"seat": "p1", "under_test": True, "agent_info": {"name": "oracle"}}],
                "verifier_result": {"rewards": {"reward": 111.0}},
            }
        ),
        encoding="utf-8",
    )
    rep_sym = regrade_report(sym_root, iso)
    code_sym = regrade_exit(rep_sym["counts"])
    rows_sym = rep_sym["rows"]
    run.require(
        "rt3b/regrade-errors",
        "corrupt-result-and-symlink-verifier-fail-nonzero",
        code_corrupt == 1
        and len(rows_corrupt) == 1
        and rows_corrupt[0]["status"] == "corrupt-trial"
        and code_sym == 1
        and len(rows_sym) == 1
        and rows_sym[0]["status"] == "corrupt-log",
        f"corrupt={(code_corrupt, rows_corrupt)} sym={(code_sym, rows_sym)}",
    )


def check_rt3b_hardening(run: Run, root: Path) -> None:
    _check_rt3b_json_and_events(run, root)
    _check_rt3b_exit_and_deep_clone(run, root)
    _check_rt3b_task_isolation_and_cli(run, root)
