from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import stale

SECRET = "untrusted traceback / private path"
Require = Callable[..., None]
Capture = Callable[[list[str]], Any]


def _make(rng: Random, key: str, condition: str, label: str, trial: int) -> stale.Row:
    solo, merged = label in ("both_pass", "solo_only"), label in ("both_pass", "merged_only")
    return dict(spec=key, sym=key, trial=trial, module="django/utils/sample.py", anchor=[34, 91],
                anchor_sym="item", mech=stale.MECHANISMS[trial % 3], cond=condition, solo_pass=solo,
                merged_pass=merged, solo_err="" if solo else SECRET, merge_err=SECRET + str(rng.randrange(30)),
                textual_conflict=label == "textual_conflict", recovered=int(condition == "comm" and merged),
                interference=int(label == "solo_only"))


def _write(file: Path, items: list[stale.Row]) -> bytes:
    data = b"".join(json.dumps(i).encode() + b"\n" for i in items)
    file.write_bytes(data)
    return data


def _reject(seed: int, path: Path, item: stale.Row, require: Require, capture: Capture) -> None:
    raw = json.dumps(item).encode()
    bad = [b"{}", b"\xff", b"[" * 1700, raw + b" " * 65536, b'{"spec":"wrong",' + raw[1:], raw + b"\n" + raw]
    issues = [dict(merged_pass=0), dict(mech="mystery"), dict(cond="unknown"), dict(anchor=[True, 9]),
              dict(interference=False), dict(trial=-2), dict(solo_err=0), dict(recovered=7), dict(spec=SECRET),
              dict(textual_conflict=True, merged_pass=True), dict(module="../sample.py"), dict(anchor=[9, 9]),
              dict(trial=True), dict(interference=1 - item["interference"]), dict(recovered=1 - item["recovered"])]
    bad.extend(json.dumps(item | patch).encode() for patch in issues)
    different = json.dumps(dict(item, cond="comm", anchor=[12, 322], recovered=int(item["merged_pass"]))).encode()
    for payload in (bad[seed % len(bad)], raw + b"\n" + different):
        path.write_bytes(payload)
        out = capture(["stale", str(path)])
        require("stale", "invalid", out.status == 3 and not out.exception and not out.stdout and SECRET not in out.stderr)


def run_checks(seed: int, root: Path, require: Require, capture: Capture) -> None:
    rng = Random(f"stale-{seed}")
    rows = []
    for trial, label in enumerate(stale.TYPES):
        owner = f"case_{rng.randrange(100000)}_{trial}"
        rows.append(_make(rng, owner, "blind", "solo_only", trial))
        rows.append(_make(rng, owner, "comm", label, trial))
    rows.extend([_make(rng, "extra", "blind", "textual_conflict", 5),
                 _make(rng, "extra", "comm", "both_pass", 5)])
    path = root / "stale.jsonl"
    rng.shuffle(rows)
    raw = _write(path, rows)
    args = ["stale", str(path), "--json", "--strict"]
    result = capture(args)
    require("stale", "valid", result.status == 0 and not result.exception and SECRET not in result.stdout)
    report = json.loads(result.stdout)
    summary = report["summary"]
    require("stale", "sha256", report["sha256"] == sha256(raw).hexdigest())
    require("stale", "aligned", summary["paired"] == 6 and not summary["unpaired"]
            and summary["paired_blind_interference"] == 5 and summary["paired_recovered"] == 2
            and summary["paired_recovered_both"] == 1 and summary["merged_after_message"] == 3)
    require("stale", "by-mechanism", sum(r["paired"] for r in report["by_mechanism"].values()) == 6)
    rng.shuffle(rows)
    _write(path, rows)
    require("stale", "ordering", json.loads(capture(args).stdout)["cases"] == report["cases"])
    _write(path, [r for r in rows if r["spec"] != "extra" or r["cond"] == "comm"])
    partial = capture(args)
    check = json.loads(partial.stdout)["summary"]
    require("stale", "unpaired", partial.status == 2 and check["unpaired"] == 1 and check["paired_recovered"] == 2
            and check["merged_after_message"] == 3)
    require("stale", "report-partial", capture(args[:2]).status == 0 and SECRET not in capture(args[:2]).stdout)
    _reject(seed, path, next(r for r in rows if r["cond"] == "blind"), require, capture)
