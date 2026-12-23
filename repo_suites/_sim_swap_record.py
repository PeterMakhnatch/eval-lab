from __future__ import annotations

import hashlib
import json
import random
import re
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _rescue_swap_record as reader
from . import rescue_grade as grade
from . import rescue_swap as swap
from .spec import TaskContent


def _example(task: TaskContent, rng: random.Random) -> grade.Result:
    outcomes = iter(["pass", "fail", "timeout", "unmeasured"])

    def fake(c: TaskContent, files: swap.Files) -> grade.Result:
        status = next(outcomes)
        checks = []
        for check in c.checks:
            sources = c.seed_files if check.name == "unit" else c.hidden_files
            names = {n for p, body in sources.items() if p.startswith("tests/") and p.endswith(".py")
                     for n in re.findall(r"^    def (test_\w+)\(", body, re.M)}
            state = "pass" if check.name == "unit" else status
            code = {"pass": 0, "fail": 1, "timeout": 124, "unmeasured": 125}[state]
            failed = [rng.choice(sorted(names))] if state == "fail" else []
            checks.append(dict(check=check.name, status=state, failed=failed, count=len(names), exit=code))
        diagnostic = grade._diagnostic(0, "R" * 10 + "FCR") if c.name == grade.WIRE else None
        return dict(task=c.name, image=grade.IMAGE, checks=checks, attribution=grade._attribution(checks),
                    diagnostic=diagnostic, passed={"pass": True, "fail": False}.get(status),
                    patch=hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest())

    with patch.object(grade, "grade", side_effect=fake):
        report = swap.evaluate(task, swap.references(task))
    return dict(report, references=True)


def _reject(path: Path) -> None:
    try:
        reader.read_report(path)
    except ValueError:
        return
    raise AssertionError("accepted inconsistent swap record")


def _render(path: Path, report: grade.Result) -> None:
    out = StringIO()
    with patch.object(grade, "_run", side_effect=AssertionError("offline only")), redirect_stdout(out):
        assert swap.main(["--render", str(path)]) == 0
    html = out.getvalue()
    assert "<script" not in html and "default-src 'none'" in html and "https://" not in html
    assert html.count("<article ") == 4 and html.count("Combined patch") == 4
    for cell in report["evidence"]:
        a, b = cell["author"], cell["receiver"]
        assert html.count(f'id="p{a}-{b}"') == 1 and cell["patch"] in html
        assert f'href="#p{a}-{b}"' in html
    assert 'class="unknown' in html and 'class="fail' in html
    if report["task"] == grade.WIRE:
        assert ("Writer’s own examples · not recorded" in html) == ("accepted" not in report["evidence"][0]["diagnostic"])


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "report.json"
    for seed in (23, 941, 20261223):
        rng = random.Random(seed)
        for task in rng.sample(list(grade.TASKS.values()), len(grade.TASKS)):
            report = _example(task, rng)
            path.write_text(json.dumps(report), encoding="utf-8")
            assert reader.read_report(path) == report
            _render(path, report)
            faults: list[tuple[tuple, object]] = [
                (("row",), "receiver"), (("task",), "other"), (("matrix", 0, 0), 1), (("matrix", 1, 0), False),
                (("evidence", 0, "author"), False), (("evidence", 2, "author"), 0), (("evidence", 0, "passed"), 1),
                (("pairs", 0), "0"*64), (("evidence", 1, "patch"), "a"*64), (("unique_receivers",), 1),
                (("evidence", 1, "checks", 0, "failed"), ["test_unsafe"]), (("evidence", 3, "checks", 0, "exit"), 124),
                (("evidence", 0, "attribution", "smoke_pass"), False), (("summary", "complete"), 0),
                (("summary", "swapped", "unknown"), 0), (("evidence", 0, "checks", 0, "status"), "unmeasured")]
            if task.name == grade.WIRE:
                faults.extend([(("evidence", 0, "diagnostic", "accepted"), 0),
                               (("evidence", 0, "diagnostic", "self_frames", "status"), "pass")])
                legacy = deepcopy(report)
                for cell in legacy["evidence"]:
                    del cell["diagnostic"]["accepted"], cell["diagnostic"]["self_frames"]
                path.write_text(json.dumps(legacy), encoding="utf-8")
                assert reader.read_report(path) == legacy
                _render(path, legacy)
                legacy["evidence"][0] = report["evidence"][0]
                path.write_text(json.dumps(legacy), encoding="utf-8")
                _reject(path)
            revised = deepcopy(report)
            revised["matrix"][0][0] = revised["evidence"][0]["passed"] = False
            revised["summary"] = swap.summarize(revised["matrix"])
            path.write_text(json.dumps(revised), encoding="utf-8")
            _reject(path)
            rng.shuffle(faults)
            for keys, bad in faults:
                copy = node = deepcopy(report)
                for key in keys[:-1]:
                    node = node[key]
                node[keys[-1]] = bad
                path.write_text(json.dumps(copy), encoding="utf-8")
                _reject(path)
    for raw in (b'{"row":"author",' + json.dumps(report).encode()[1:], b" " * (reader.MAX_BYTES + 1), b"\xff"):
        path.write_bytes(raw)
        _reject(path)
    path.write_text(json.dumps(report), encoding="utf-8")
    link = root / "linked.json"
    link.symlink_to(path.resolve())
    _reject(link)
