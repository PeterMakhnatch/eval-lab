from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from worldwatch import __version__
from worldwatch._sim_cases import SimRun
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch.cli import main, main_audit

_STEP = "s11/cli-compat-github"
CaptureResult = tuple[int, str, str, str]
Handler = Callable[[Sequence[str]], int]


def _capture(handler: Handler, argv: list[str]) -> CaptureResult:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = handler(argv)
        except SystemExit as exc:
            status = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        except BaseException as exc:
            return -1, stdout.getvalue(), stderr.getvalue(), f"{type(exc).__name__}: {exc}"
    return status, stdout.getvalue(), stderr.getvalue(), ""


def _audit(argv: list[str]) -> CaptureResult:
    return _capture(main_audit, argv)


def _worldwatch(argv: list[str]) -> CaptureResult:
    return _capture(main, argv)


def _json_report(output: str) -> dict[str, Any]:
    value = json.loads(output)
    assert isinstance(value, dict)
    return value


def _require_success(run: SimRun, invariant: str, result: CaptureResult) -> None:
    run.require(_STEP, invariant, result[0] == 0 and not result[3], result[3] or result[2])


def _write_preflight_task(root: Path) -> Path:
    task = root / "strict-task"
    (task / "environment/seat").mkdir(parents=True, exist_ok=True)
    (task / "environment/world").mkdir(parents=True, exist_ok=True)
    (task / "tests").mkdir(parents=True, exist_ok=True)
    (task / "solution").mkdir(parents=True, exist_ok=True)
    (task / "task.toml").write_text(
        'schema_version = "1.4"\n'
        'artifacts = ["/logs/world/events.jsonl"]\n'
        '[task]\nname = "sim/strict"\n'
        '[metadata]\nfamily = "sim"\ncondition = "strict"\ninstance = 1\n'
        '[verifier]\ntimeout_sec = 120.0\n'
        '[agent]\ntimeout_sec = 600.0\nnetwork_mode = "no-network"\n'
        '[environment]\nbuild_timeout_sec = 600.0\n'
        '[agents.p1]\n',
        encoding="utf-8",
    )
    dockerfile = "FROM python:3.13-slim\n"
    (task / "environment/Dockerfile").write_text(dockerfile, encoding="utf-8")
    (task / "environment/seat/Dockerfile").write_text(dockerfile, encoding="utf-8")
    ignore = "**/__pycache__\n*.pyc\n.DS_Store\n"
    (task / "environment/.dockerignore").write_text(ignore, encoding="utf-8")
    (task / "environment/seat/.dockerignore").write_text(ignore, encoding="utf-8")
    (task / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n  p1:\n    build: seat\n",
        encoding="utf-8",
    )
    (task / "tests/verify.py").write_text("print('ok')\n", encoding="utf-8")
    (task / "solution/solve.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return task


def _check_bare_and_label(run: SimRun, clean: Path) -> dict[str, int]:
    bare_text = _audit([str(clean)])
    explicit_text = _audit(["audit", str(clean)])
    bare_json = _audit([str(clean), "--json"])
    explicit_json = _audit(["audit", str(clean), "--json"])
    run.require(_STEP, "bare-text-equals-audit", bare_text == explicit_text, repr(bare_text))
    run.require(_STEP, "bare-json-equals-audit", bare_json == explicit_json, repr(bare_json))
    _require_success(run, "bare-json-success", bare_json)
    labeled = _audit([f"labeled={clean}", "--json"])
    _require_success(run, "labeled-json-success", labeled)
    label_ok = False
    if labeled[0] == 0 and not labeled[3]:
        label_ok = [arm.get("arm") for arm in _json_report(labeled[1]).get("arms", [])] == ["labeled"]
    run.require(_STEP, "label-preserved", label_ok, labeled[3])
    return {"bare_text": bare_text[0], "bare_json": bare_json[0], "labeled": labeled[0]}


def _check_github_and_out(run: SimRun, job: Path, clean: Path, root: Path) -> dict[str, int]:
    split = _audit(["--split", str(job), "--github"])
    _require_success(run, "split-github-success", split)
    run.require(_STEP, "split-github-markdown", "Harbor" in split[1] and not split[2])
    conflict = _audit([str(clean), "--github", "--json"])
    run.require(
        _STEP, "github-json-exit-3",
        conflict[0] == 3 and "--github and --json are mutually exclusive" in conflict[2] and not conflict[3],
        repr(conflict),
    )
    markdown_path = root / "audit.md"
    redirected = _audit([str(clean), "--github", "--out", str(markdown_path)])
    _require_success(run, "github-out-success", redirected)
    run.require(
        _STEP, "github-out-file-and-empty-stdout",
        markdown_path.is_file() and bool(markdown_path.read_text(encoding="utf-8"))
        and redirected[1] == "" and redirected[2] == f"harbor-audit: wrote {markdown_path}\n",
        repr(redirected),
    )
    html_path = root / "audit.html"
    html = _audit([str(clean), "--out", str(html_path)])
    _require_success(run, "html-out-success", html)
    html_text = html_path.read_text(encoding="utf-8") if html_path.is_file() else ""
    run.require(
        _STEP, "html-out-writes-html-and-keeps-payload",
        "<html" in html_text and "Content-Security-Policy" in html_text and bool(html[1]) and not html[2],
        repr(html),
    )
    return {"split": split[0], "conflict": conflict[0], "markdown": redirected[0], "html": html[0]}


def _check_argv_edges(run: SimRun, root: Path, rng: Random) -> dict[str, int]:
    literal_root = root / "literal"
    literal_trial = _write_cooper_trial(literal_root, "talk_clean", rng)
    literal_trial.rename(literal_root / "diff")
    previous = Path.cwd()
    try:
        os.chdir(literal_root)
        literal = _audit(["./diff", "--json"])
    finally:
        os.chdir(previous)
    _require_success(run, "literal-diff-directory-audits", literal)
    missing = _audit([str(root / "missing"), "--json"])
    empty = _audit([])
    help_result = _audit(["-h"])
    version = _audit(["--version"])
    run.require(_STEP, "missing-directory-exit-3", missing[0] == 3 and not missing[3], repr(missing))
    run.require(_STEP, "empty-argv-exit-2", empty[0] == 2 and not empty[3], repr(empty))
    run.require(_STEP, "help-exit-0", help_result[0] == 0 and "usage: harbor-audit" in help_result[1], repr(help_result))
    run.require(
        _STEP, "version-output",
        version[0] == 0 and version[1] == f"harbor-audit {__version__}\n" and not version[3],
        repr(version),
    )
    return {"literal": literal[0], "missing": missing[0], "empty": empty[0], "help": help_result[0]}


def _check_sibling_dispatch(run: SimRun, job: Path, clean: Path, task: Path) -> dict[str, int]:
    from worldwatch.preflight import run_preflight

    _, expected_preflight = run_preflight([str(task)], policy="strict-isolation")
    diff = _audit(["diff", f"a={clean}", f"b={clean}", "--json"])
    pace = _audit(["pace", str(job), "--split", "--json"])
    view = _audit(["view", str(clean), "--json"])
    preflight = _audit(["preflight", str(task), "--policy", "strict-isolation", "--json"])
    _require_success(run, "diff-dispatch", diff)
    _require_success(run, "pace-dispatch", pace)
    _require_success(run, "view-dispatch", view)
    run.require(
        _STEP, "preflight-strict-dispatch",
        preflight[0] == expected_preflight and not preflight[3], repr(preflight),
    )
    commands = []
    for result in (diff, pace, view, preflight):
        if result[0] >= 0 and result[1] and not result[3]:
            commands.append(_json_report(result[1]).get("command"))
    run.require(_STEP, "dispatch-report-commands", commands == ["diff", "pace", "storyboard", "preflight"], repr(commands))
    if preflight[0] in (0, 1) and not preflight[3]:
        policy = _json_report(preflight[1]).get("policy")
        run.require(_STEP, "preflight-policy-forwarded", policy == "strict-isolation", repr(policy))
    return {"diff": diff[0], "pace": pace[0], "view": view[0], "preflight": preflight[0]}


def _check_worldwatch_github(run: SimRun, clean: Path) -> dict[str, int]:
    audit = _worldwatch(["audit", str(clean), "--github"])
    compare = _worldwatch(["compare", f"a={clean}", f"b={clean}", "--github"])
    _require_success(run, "worldwatch-audit-github", audit)
    _require_success(run, "worldwatch-compare-github", compare)
    run.require(_STEP, "worldwatch-github-payloads", "Harbor" in audit[1] and "Harbor" in compare[1])
    return {"audit": audit[0], "compare": compare[0]}


def exercise_s11_cli_compat_github(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    job = root / "job"
    for mode in ("talk_clean", "silent", "solo"):
        _write_cooper_trial(job, mode, rng)
    clean = job / "talk_clean"
    task = _write_preflight_task(root)
    codes = _check_bare_and_label(run, clean)
    codes.update(_check_github_and_out(run, job, clean, root))
    codes.update(_check_argv_edges(run, root, rng))
    codes.update(_check_sibling_dispatch(run, job, clean, task))
    codes.update(_check_worldwatch_github(run, clean))
    run.record("s11_cli_compat_github", codes)
