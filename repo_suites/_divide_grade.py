from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch as replace

from . import rescue_grade as grader
from . import suite_cache, suite_migration
from .spec import Check, TaskContent

TASKS = (suite_cache.CONTENT, suite_migration.CONTENT)
Row = dict[str, Any]
_TEST = re.compile(r"^(test_\w+) \(([\w.]+)\) \.\.\. (ok|FAIL|ERROR)?$", re.M)
_BAD = re.compile(r"^(?:FAIL|ERROR): (test_\w+) \(([\w.]+)\)", re.M)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _expected(task: TaskContent, check: Check) -> dict[str, str]:
    assert check.argv[:-1] == ("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p")
    filename = check.argv[-1]
    tree = ast.parse(task.hidden_files["tests/acceptance/" + filename])
    names = [(f.name, f"{filename[:-3]}.{c.name}.{f.name}") for c in tree.body if isinstance(c, ast.ClassDef)
             for f in c.body if isinstance(f, ast.FunctionDef) and f.name.startswith("test_")]
    assert 0 < len(names) == len(dict(names)) <= 128
    return dict(names)


def _result(check: Check, names: dict[str, str], code: int, text: str) -> Row:
    parsed = grader._result(check, set(names), code, text)
    tests, errors = _TEST.findall(text), _BAD.findall(text)
    subs = re.findall(r"^  (test_\w+) \(([\w.]+)\) \(.*\) \.\.\. (?:FAIL|ERROR)$", text, re.M)
    opened = {(k, label) for k, label, status in tests if not status}
    closed = [(k, label) for k, label, status in tests if status]
    events = [(k, label) for k, label, state in tests if state in ("FAIL", "ERROR")] + subs
    failed = {k for k, _ in events}
    ok = (len(opened) + len(closed) == len(tests) and opened == set(subs) and len(set(closed)) == len(closed)
          and set(opened).union(closed) == set(names.items()) and Counter(events) == Counter(errors)
          and not any(k in failed and status == "ok" for k, _, status in tests)
          and failed == set(parsed["failed"]) == {k for k, _ in errors}
          and not re.search(r"(?m)^(?:ImportError|ModuleNotFoundError|SyntaxError|IndentationError):", text))
    if code == 1:
        totals = re.findall(r"(?m)^FAILED \(((?:(?:failures|errors)=\d{1,5}(?:, )?){1,2})\)$", text)
        ok = ok and bool(errors) and len(totals) == 1 and sum(map(int, re.findall(r"\d+", totals[0]))) == len(errors)
    status = parsed["status"] if ok and parsed["status"] in ("pass", "fail") else "unmeasured"
    return dict(check=check.name, expected=len(names), count=parsed["count"], exit=code, status=status,
                ids_sha256=_sha("\n".join(sorted({label for _, label, _ in tests}))),
                failed_sha256=sorted(_sha(name) for name in failed if name in names))


def _once(task: TaskContent, files: dict[str, str]) -> list[Row]:
    assert 1 <= len(task.checks) <= 3 and len(files) <= 32
    with tempfile.TemporaryDirectory(prefix="divide-") as tmp:
        root = Path(tmp).resolve() / "task"
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        for name, source in files.items():
            assert not Path(name).is_absolute() and ".." not in Path(name).parts
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            for directory in dest.parents:
                if directory == root:
                    break
                directory.chmod(0o755)
            with dest.open("xb") as stream:
                stream.write(source.encode())
            dest.chmod(0o444)
        rows = []
        for check in task.checks:
            names = _expected(task, check)
            try:
                code, text = grader._run(root, (*check.argv, "-v"))
            except (OSError, subprocess.SubprocessError, OverflowError):
                code, text = -1, ""
            rows.append(_result(check, names, code, text))
    return rows


def measure(task: TaskContent, patch: dict[str, str]) -> Row:
    if not any(task is original for original in TASKS):
        raise ValueError("unsupported task")
    paths = {p for owner in task.seats for p in task.role_paths[owner]}
    assert len(paths) == 4 and paths <= task.seed_files.keys() and not paths.intersection(task.hidden_files)
    if type(patch) is not dict or (patch and set(patch) != paths):
        raise ValueError("supply all four owned files or the empty seed control")
    if not all(type(v) is str and v.strip() and len(v.encode()) <= 22000 and "\0" not in v for v in patch.values()):
        raise ValueError("invalid source file")
    files = {**task.seed_files, **patch, **task.hidden_files}
    first, second = (_once(task, files) for _ in range(2))
    states = {item["status"] for item in first + second}
    if "unmeasured" in states:
        status = "unmeasured"
    elif first != second:
        status = "disagreement"
    else:
        status = "fail" if "fail" in states else "pass"
    return dict(task=task.name, image=grader.IMAGE, status=status, checks=first, repeats=2,
                repeat_checks=second, patch_sha256=_sha(json.dumps(patch, sort_keys=True, separators=(",", ":"))),
                files_sha256={p: _sha(files[p]) for p in sorted(paths)})


def _scenario(task: TaskContent, gold: dict[str, str], fault: str) -> None:
    calls = []

    def fake(folder: Path, argv: tuple[str, ...]) -> tuple[int, str]:
        assert argv[-1] == "-v" and all((folder / p).read_text() == s for p, s in gold.items())
        calls.append(folder)
        names = _expected(task, task.checks[(len(calls) - 1) % len(task.checks)])
        labels = [f"{n} ({k})" for n, k in names.items()]
        if fault == "io":
            raise TimeoutError
        if fault == "duplicate":
            labels.append(labels[0])
        failure = fault in ("failure", "import", "subtest") or (fault == "conflict" and len(calls) == 1)
        body = "".join(k + " ... ok\n" for k in labels)
        if failure:
            body = body.replace(" ... ok", " ... FAIL", 1) + "FAIL: " + labels[0] + "\n"
        if fault == "subtest":
            body = labels[0] + " ... \n  " + labels[0] + " (item=1) ... FAIL\n" + body + "FAIL: " + labels[0] + " (item=1)\n"
        if fault == "import":
            body += "ImportError: unavailable\n"
        end = "FAILED (failures=1)" if failure or fault == "exit" else "OK"
        if fault == "subtest":
            end = "FAILED (failures=2)"
        log = f"{body}Ran {len(names)} tests in 0.1s\n\n{end}\n"
        return int(end != "OK"), "" if fault == "missing" else log

    with replace.object(grader, "_run", fake):
        result = measure(task, gold)
    assert len(calls) == 2 * len(task.checks) and not any(p.exists() for p in calls)
    expected = {"none": "pass", "failure": "fail", "subtest": "fail", "conflict": "disagreement"}.get(fault, "unmeasured")
    assert result["status"] == expected and "test_" not in json.dumps(result)


def run_checks(root: Path) -> None:
    assert root.is_dir()
    rng = Random(2026122803)
    for task in TASKS:
        gold = {p: s for role in task.gold_files.values() for p, s in role.items()}
        for fault in rng.sample(("none", "failure", "exit", "io", "conflict", "missing", "duplicate", "import", "subtest"), 9):
            _scenario(task, gold, fault)
