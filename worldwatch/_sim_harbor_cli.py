from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from contextlib import chdir, redirect_stderr, redirect_stdout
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


_AUDIT_CLIS = (("harbor-audit", _audit, ()), ("worldwatch", _worldwatch, ("audit",)))


def _json_report(output: str) -> dict[str, Any]:
    value = json.loads(output)
    assert isinstance(value, dict)
    return value


def _require_success(run: SimRun, invariant: str, result: CaptureResult) -> None:
    run.require(_STEP, invariant, result[0] == 0 and not result[3], result[3] or result[2])


def _require_error(
    run: SimRun, case: str, result: CaptureResult, code: int, *markers: str,
) -> None:
    status, stdout, stderr, exception = result
    missing = tuple(marker for marker in markers if marker not in stderr)
    traceback = "Traceback" in stdout or "Traceback" in stderr
    run.require(
        _STEP, case, status == code and not (stdout or exception or missing or traceback),
        f"exit={status} expected={code} missing={missing!r} stdout={bool(stdout)} "
        f"traceback={traceback} exception={exception.partition(':')[0]!r}",
    )


def _audit_arms_match(payload: str | bytes, expected: dict[str, str]) -> bool:
    try:
        report = json.loads(payload)
    except ValueError:
        return False
    if not isinstance(report, dict) or report.get("schema_version") != "harbor-audit/v1":
        return False
    arms = report.get("arms")
    if not isinstance(arms, list) or len(arms) != len(expected):
        return False
    return all(any(
        isinstance(arm, dict) and arm.get("arm") == label and arm.get("path") == path
        and arm.get("total_trials") == 1 for arm in arms
    ) for label, path in expected.items())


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


def _check_bare_audit(run: SimRun, clean: Path) -> dict[str, int]:
    bare_text = _audit([str(clean)])
    explicit_text = _audit(["audit", str(clean)])
    bare_json = _audit([str(clean), "--json"])
    explicit_json = _audit(["audit", str(clean), "--json"])
    run.require(_STEP, "bare-text-equals-audit", bare_text == explicit_text, repr(bare_text))
    run.require(_STEP, "bare-json-equals-audit", bare_json == explicit_json, repr(bare_json))
    _require_success(run, "bare-json-success", bare_json)
    labeled = _audit([f"labeled={clean}", "--json"])
    _require_success(run, "labeled-json-success", labeled)
    run.require(_STEP, "label-preserved", _audit_arms_match(labeled[1], {"labeled": str(clean.resolve())}))
    return {"bare_text": bare_text[0], "bare_json": bare_json[0]}


def _check_github_and_out(run: SimRun, job: Path, clean: Path, root: Path) -> dict[str, int]:
    split = _audit(["--split", str(job), "--github"])
    _require_success(run, "split-github-success", split)
    run.require(_STEP, "split-github-markdown", "Harbor" in split[1] and not split[2])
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
    return {"split": split[0], "markdown": redirected[0], "html": html[0]}


def _check_invalid_argv(run: SimRun, root: Path, clean: Path, task: Path, rng: Random) -> None:
    flags = ["--github", "--json"]
    rng.shuffle(flags)
    unknown = f"no-such-command-{rng.randrange(1_000_000)}"
    with chdir(root):
        for prog, cli, prefix in _AUDIT_CLIS:
            operand = str(clean)
            cases = (
                ("empty-argv", [], 2, ("required", "COMMAND")),
                ("github-json", [*prefix, operand, *flags], 3, ("--github", "--json", "mutually exclusive")),
                ("invalid-policy", ["preflight", str(task), "--policy", "no-policy"], 2, ("--policy", "invalid choice", "no-policy")),
                ("missing-operand", ["audit"], 2, ("required", "TARGET")),
                ("missing-path", [*prefix, "absent-trial"], 3, ("does not exist", "absent-trial")),
                ("empty-label", [*prefix, f"={operand}", "--json"], 3, ("does not exist", clean.name)),
                ("unknown-flag", [*prefix, operand, "--no-such-flag"], 2, ("unrecognized arguments", "--no-such-flag")),
                ("unknown-sim-command", ["sim", unknown], 2, ("invalid choice", unknown)),
                ("same-output", [*prefix, operand, "--html", "collision.html", "--out", "./collision.html"],
                 3, ("--html", "--out", "same path")),
            )
            for name, argv, code, markers in cases:
                _require_error(run, f"{prog}-{name}", cli(argv), code, prog, *markers)
            if prog == "harbor-audit":
                _require_error(run, f"{prog}-unknown-as-path", cli([unknown]), 3, prog, "does not exist", unknown)
            else:
                _require_error(run, f"{prog}-unknown-command", cli([unknown]), 2, prog, "invalid choice", unknown)
            run.require(_STEP, f"{prog}-conflict-no-file", not Path("collision.html").exists())


def _check_argv_edges(run: SimRun, root: Path, rng: Random) -> None:
    literal_root = root / "literal"
    trial = _write_cooper_trial(literal_root, "talk_clean", rng)
    names = ["diff", "view", "pace", "preflight"]
    rng.shuffle(names)
    hostile = f"""label-{rng.randrange(1_000)} | <&> "'"""
    with chdir(literal_root):
        for name in names:
            trial = trial.rename(literal_root / name)
            literal = f"./{name}"
            for prog, cli, prefix in _AUDIT_CLIS:
                for case, operand, label in (
                    ("literal", literal, name), ("labeled", f"{hostile}={literal}", hostile),
                ):
                    status, stdout, stderr, exc = cli([*prefix, operand, "--json"])
                    matches = _audit_arms_match(stdout, {label: str(trial.resolve())})
                    run.require(
                        _STEP, f"{prog}-{case}-{name}", status == 0 and not stderr and not exc and matches,
                        f"exit={status} stderr={bool(stderr)} exception={bool(exc)} expected_arm={matches}",
                    )
    for prog, cli, _ in _AUDIT_CLIS:
        status, stdout, stderr, exc = cli(["-h"])
        run.require(_STEP, f"{prog}-help", status == 0 and f"usage: {prog}" in stdout and not stderr and not exc)
        run.require(_STEP, f"{prog}-version", cli(["--version"]) == (0, f"{prog} {__version__}\n", "", ""))


def _check_output_symlinks(run: SimRun, root: Path, clean: Path, rng: Random) -> None:
    outputs = root / "outputs"
    outputs.mkdir()
    for prog, cli, prefix in _AUDIT_CLIS:
        for flag, suffix in (("--out", ".md"), ("--out", ".html"), ("--html", ".html")):
            case = f"{prog}-{flag[2:]}{suffix}-symlink"
            sentinel = root / f"{case}.sentinel"
            contents = rng.randbytes(32)
            sentinel.write_bytes(contents)
            dest = outputs / f"{case}{suffix}"
            target = Path("..") / sentinel.name
            dest.symlink_to(target)
            result = cli([*prefix, str(clean), "--github", flag, str(dest)])
            _require_error(run, f"{case}-refused", result, 3, prog, dest.name, "symlink")
            run.require(_STEP, f"{case}-link-preserved", dest.is_symlink() and dest.readlink() == target)
            run.require(_STEP, f"{case}-target-preserved", sentinel.is_file() and sentinel.read_bytes() == contents)


def _audit_output_bytes(
    run: SimRun, case: str, fmt: str, cli: Callable[[list[str]], CaptureResult],
    argv: list[str], html: Path, expected: dict[str, str],
) -> bytes:
    if fmt == "html":
        html.unlink(missing_ok=True)
        flags = ["--out", str(html)]
    else:
        flags = [f"--{fmt}"]
    status, stdout, stderr, exc = cli([*argv, *flags])
    if fmt == "html":
        payload = html.read_bytes() if html.is_file() and not html.is_symlink() else b""
        shape = (b"Content-Security-Policy" in payload and b"<html" in payload and bool(stdout)
                 and all(label.encode() in payload for label in expected))
    else:
        payload = stdout.encode("utf-8")
        if fmt == "json":
            shape = _audit_arms_match(payload, expected)
        else:
            shape = payload.startswith(b"## Harbor Audit:") and all(
                f"| {label} |".encode() in payload for label in expected
            )
    run.require(
        _STEP, f"{case}-valid", status == 0 and not stderr and not exc and shape,
        f"exit={status} stderr={bool(stderr)} exception={bool(exc)} expected_format_and_arms={shape}",
    )
    return payload


def _check_stable_outputs(run: SimRun, job: Path, root: Path) -> None:
    expected = {"z-clean": str((job / "talk_clean").resolve()), "a-silent": str((job / "silent").resolve())}
    operands = [f"{label}={path}" for label, path in expected.items()]
    html = root / "stability.html"
    for fmt in ("json", "github", "html"):
        snapshots: dict[tuple[str, str], bytes] = {}
        for prog, cli, prefix in _AUDIT_CLIS:
            for order, arms in (("forward", operands), ("reverse", operands[::-1])):
                case = f"{prog}-{fmt}-{order}"
                argv = [*prefix, *arms]
                first = _audit_output_bytes(run, f"{case}-first", fmt, cli, argv, html, expected)
                repeat = _audit_output_bytes(run, f"{case}-repeat", fmt, cli, argv, html, expected)
                run.require(_STEP, f"{case}-repeat-bytes", first == repeat, "identical argv produced different bytes")
                snapshots[prog, order] = first
        for order in ("forward", "reverse"):
            run.require(_STEP, f"stable-{fmt}-{order}-alias-bytes",
                        snapshots["harbor-audit", order] == snapshots["worldwatch", order])
        fwd_raw, rev_raw = snapshots["harbor-audit", "forward"].decode("utf-8"), snapshots["harbor-audit", "reverse"].decode("utf-8")
        if fmt == "json":
            fwd, rev = json.loads(fwd_raw), json.loads(rev_raw)
            same = (
                [a["arm"] for a in rev["arms"]] == [a["arm"] for a in fwd["arms"]][::-1]
                and all(fwd[k] == rev[k] for k in ("verdict", "passed", "counts", "coverage", "ecosystems", "detectors", "trials"))
                and {f["code"] for f in fwd["findings"]} == {f["code"] for f in rev["findings"]}
            )
            run.require(_STEP, "stable-json-operand-order-semantics", same, f"fwd={fwd['verdict']} rev={rev['verdict']}")
        else:
            fwd_ok = 0 <= fwd_raw.find("z-clean") < fwd_raw.find("a-silent")
            rev_ok = 0 <= rev_raw.find("a-silent") < rev_raw.find("z-clean")
            run.require(_STEP, f"stable-{fmt}-operand-order-preserved", fwd_ok and rev_ok, f"fwd_ok={fwd_ok} rev_ok={rev_ok}")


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
    codes = _check_bare_audit(run, clean)
    codes.update(_check_github_and_out(run, job, clean, root))
    _check_invalid_argv(run, root, clean, task, rng)
    _check_argv_edges(run, root, rng)
    _check_output_symlinks(run, root, clean, rng)
    _check_stable_outputs(run, job, root)
    codes.update(_check_sibling_dispatch(run, job, clean, task))
    codes.update(_check_worldwatch_github(run, clean))
    run.record("s11_cli_compat_github", codes)
