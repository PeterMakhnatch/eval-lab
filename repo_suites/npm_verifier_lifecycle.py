from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple, TypedDict
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
SCRIPT = "verify"
HOOK = "preverify"
HOOK_MARKER = "rs-preverify.marker"
SCRIPT_MARKER = "rs-verify.marker"
HOOK_EXIT = 23
SCRIPTS = {
    HOOK: f"printf ran > {HOOK_MARKER} && exit {HOOK_EXIT}",
    SCRIPT: f"printf ran > {SCRIPT_MARKER}",
}
PACKAGE = {"name": "rs-npm-verifier-lifecycle", "version": "0.0.0", "private": True, "scripts": SCRIPTS}
CONFIG_KEY = "ignore-scripts"
ENV_KEY = "npm_config_ignore_scripts"
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 300.0
MAX_NPMRC_BYTES = 65536
MAX_OUTPUT_CHARS = 4096
MAX_LAUNCHES = 4
Launch = Callable[[Sequence[str], Path, Mapping[str, str], float], tuple[int, str]]
STAGES: tuple[tuple[str, tuple[str, ...], bool | None], ...] = (
    ("positive control", (f"--{CONFIG_KEY}=false",), True),
    ("negative control", (f"--{CONFIG_KEY}=true",), False),
    ("selected launch", (), None),
)


class Observation(NamedTuple):
    returncode: int
    hook_ran: bool
    script_ran: bool


class Report(TypedDict):
    schema: int
    npm: str
    script: str
    hook: str
    project_npmrc: bool
    ignore_scripts: str
    ignore_scripts_env: list[str]
    returncode: int
    hook_ran: bool
    script_ran: bool
    hook_skipped_with_success: bool
    ok: bool


def _timeout(raw: str) -> float:
    message = f"must be a number of seconds above 0 and at most {MAX_TIMEOUT:g}"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.npm_verifier_lifecycle",
        description=f"Run npm run {SCRIPT} in a scratch package whose {HOOK} hook fails, and report when "
        "the active npm configuration skips the hook and returns success.",
        epilog=f"The probe inherits the environment and the user and global npmrc files. 2 controls set "
        f"--{CONFIG_KEY} on the command line; the selected launch sets nothing. "
        "Exit: 0 advisory or clean, 1 strict finding, 2 invalid input or inconclusive probe.",
        allow_abbrev=False,
    )
    parser.add_argument("--npm", default="npm", help="npm executable name or path; defaults to npm")
    parser.add_argument(
        "--npmrc", type=Path,
        help="copy this project .npmrc into the scratch package; the report never quotes it",
    )
    parser.add_argument(
        "--timeout", type=_timeout, default=DEFAULT_TIMEOUT,
        help=f"seconds for each npm launch; defaults to {DEFAULT_TIMEOUT:g}",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the hook is skipped with success")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _launch(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
    assert argv and cwd.is_dir() and 0 < timeout <= MAX_TIMEOUT
    with subprocess.Popen(
        list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True,
    ) as proc:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    return proc.returncode, stdout[:MAX_OUTPUT_CHARS]


def _read_npmrc(path: Path | None) -> bytes | None:
    if path is None:
        return None
    if not path.is_file():
        raise ValueError(f"--npmrc is not a file: {path}")
    with path.open("rb") as handle:
        data = handle.read(MAX_NPMRC_BYTES + 1)
    if len(data) > MAX_NPMRC_BYTES:
        raise ValueError(f"--npmrc is larger than {MAX_NPMRC_BYTES} bytes: {path}")
    return data


def _scratch(parent: Path, name: str, npmrc: bytes | None) -> Path:
    package = parent / name
    package.mkdir()
    (package / "package.json").write_text(canon(PACKAGE) + "\n", encoding="utf-8")
    if npmrc is not None:
        (package / ".npmrc").write_bytes(npmrc)
    return package


def _observe(
    launch: Launch, npm: str, package: Path, stage: tuple[str, tuple[str, ...], bool | None],
    env: Mapping[str, str], timeout: float,
) -> Observation:
    name, flags, expected = stage
    try:
        code, _ = launch((npm, "run", SCRIPT, *flags), package, env, timeout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{name}: npm run {SCRIPT} timed out after {timeout:g} s") from exc
    except OSError as exc:
        raise ValueError(f"{name}: could not start npm: {exc.strerror or exc}") from exc
    seen = Observation(code, (package / HOOK_MARKER).is_file(), (package / SCRIPT_MARKER).is_file())
    if seen.hook_ran == seen.script_ran or seen.hook_ran == (code == 0):
        raise ValueError(
            f"{name}: inconsistent observation (exit status {code}, {HOOK} ran: {seen.hook_ran}, "
            f"{SCRIPT} ran: {seen.script_ran})"
        )
    if expected is not None and seen.hook_ran is not expected:
        wanted = "run" if expected else "be skipped"
        raise ValueError(f"{name}: expected the {HOOK} hook to {wanted} with {' '.join(flags)}")
    return seen


def _config_value(launch: Launch, npm: str, package: Path, env: Mapping[str, str], timeout: float) -> str:
    try:
        code, stdout = launch((npm, "config", "get", CONFIG_KEY), package, env, timeout)
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"
    value = stdout.strip()
    return value if code == 0 and value in ("true", "false") else "unknown"


def build_report(
    npm: str = "npm", npmrc: Path | None = None, timeout: float = DEFAULT_TIMEOUT, *,
    env: Mapping[str, str] | None = None, launch: Launch | None = None, root: Path | None = None,
) -> Report:
    if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be above 0 and at most {MAX_TIMEOUT:g} seconds")
    active = dict(os.environ if env is None else env)
    run = _launch if launch is None else launch
    found = shutil.which(npm, path=active.get("PATH", os.defpath))
    if found is None:
        raise ValueError(f"npm executable not found: {npm}")
    resolved = os.path.abspath(found)
    project = _read_npmrc(npmrc)
    assert len(STAGES) + 1 == MAX_LAUNCHES
    with TemporaryDirectory(prefix="rs-npm-lifecycle-", dir=root) as raw:
        parent = Path(raw)
        seen = [
            _observe(run, resolved, _scratch(parent, f"stage-{index}", project), stage, active, timeout)
            for index, stage in enumerate(STAGES)
        ]
        setting = _config_value(run, resolved, _scratch(parent, "config", project), active, timeout)
    selected = seen[-1]
    skipped = not selected.hook_ran
    assert skipped == selected.script_ran == (selected.returncode == 0)
    return {
        "schema": SCHEMA,
        "npm": npm,
        "script": SCRIPT,
        "hook": HOOK,
        "project_npmrc": project is not None,
        "ignore_scripts": setting,
        "ignore_scripts_env": sorted(name for name in active if name.lower() == ENV_KEY),
        "returncode": selected.returncode,
        "hook_ran": selected.hook_ran,
        "script_ran": selected.script_ran,
        "hook_skipped_with_success": skipped,
        "ok": not skipped,
    }


def format_text(report: Report) -> str:
    verdict = "NOT FOUND" if report["ok"] else "FOUND"
    action = "ran" if report["hook_ran"] else "skipped"
    names = ", ".join(report["ignore_scripts_env"]) or "none"
    return (
        f"{verdict}: npm run {report['script']} {action} the failing {report['hook']} hook and exited "
        f"{report['returncode']} ({CONFIG_KEY}={report['ignore_scripts']}, environment: {names}, "
        f"project npmrc: {'yes' if report['project_npmrc'] else 'no'})"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.npm, args.npmrc, args.timeout, env=os.environ, launch=_launch)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


_DST_STUB = """#!/bin/sh
ignore="${npm_config_ignore_scripts:-false}"
for word in "$@"; do
  case "$word" in --ignore-scripts=*) ignore="${word#--ignore-scripts=}" ;; esac
done
if [ "${RS_FAKE_NPM:-}" = hang ]; then sleep 5; fi
[ -f package.json ] || exit 65
if [ "$1 $2" = "config get" ]; then printf '%s\\n' "$ignore"; exit 0; fi
[ "$1 $2" = "run @SCRIPT@" ] || exit 64
if [ "$ignore" != true ]; then sh -c '@HOOK_BODY@' || exit $?; fi
sh -c '@SCRIPT_BODY@'
"""
_DST_MATRIX: tuple[tuple[dict[str, str], str | None, bool], ...] = (
    ({}, None, False),
    ({ENV_KEY: "true"}, None, True),
    ({ENV_KEY.upper(): "true"}, None, True),
    ({ENV_KEY: "false"}, f"{CONFIG_KEY}=true\n", False),
    ({}, f"{CONFIG_KEY}=true\n", True),
    ({}, f"{CONFIG_KEY}=false\n", False),
)
_DST_RUN_FAULTS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("timeout", (0, 1, 2)), ("oserror", (0, 1, 2)), ("crash", (0, 1, 2)),
    ("swallow", (0, 2)), ("mask", (0, 2)), ("nonzero", (1,)),
)


def _fake_ignore(words: Sequence[str], cwd: Path, env: Mapping[str, str]) -> bool:
    for word in words:
        if word.startswith(f"--{CONFIG_KEY}="):
            return word.endswith("=true")
    for name, value in env.items():
        if name.lower() == ENV_KEY:
            return value == "true"
    project = cwd / ".npmrc"
    return project.is_file() and f"{CONFIG_KEY}=true" in project.read_text(encoding="utf-8").splitlines()


class _FakeNpm:
    def __init__(self, fault: str = "", fault_call: int | None = None) -> None:
        self.fault = fault
        self.fault_call = fault_call
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        index = len(self.calls)
        words = tuple(argv[1:])
        self.calls.append(words)
        assert index < MAX_LAUNCHES and 0 < timeout <= MAX_TIMEOUT and Path(argv[0]).is_absolute()
        fault = self.fault if self.fault_call in (None, index) else ""
        if fault == "timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if fault == "oserror":
            raise PermissionError(13, "Permission denied")
        if fault == "crash":
            return 1, ""
        ignore = _fake_ignore(() if fault == "noflags" else words, cwd, env)
        if words == ("config", "get", CONFIG_KEY):
            return 0, "maybe\n" if fault == "garbage" else f"{str(ignore).lower()}\n"
        assert words[:2] == ("run", SCRIPT), words
        scripts = json.loads((cwd / "package.json").read_text(encoding="utf-8"))["scripts"]
        code = 0
        for name in (SCRIPT,) if ignore else (HOOK, SCRIPT):
            code = subprocess.run(
                ["/bin/sh", "-c", scripts[name]], cwd=cwd, env={"PATH": os.defpath},
                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False,
            ).returncode
            if code != 0 and fault != "swallow":
                break
        if fault in ("swallow", "mask"):
            return 0, ""
        return (1 if fault == "nonzero" else code), ""


def _dst_invoke(
    args: Sequence[str], env: Mapping[str, str], fake: _FakeNpm | None = None
) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    seam = {} if fake is None else {"_launch": fake}
    with patch.dict(os.environ, env, clear=True), patch.dict(globals(), seam), \
            redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_stub(directory: Path) -> Path:
    directory.mkdir()
    stub = directory / "npm"
    text = _DST_STUB.replace("@SCRIPT@", SCRIPT)
    text = text.replace("@HOOK_BODY@", SCRIPTS[HOOK]).replace("@SCRIPT_BODY@", SCRIPTS[SCRIPT])
    assert "_BODY@" not in text and not any("'" in body for body in SCRIPTS.values())
    stub.write_text(text, encoding="ascii")
    stub.chmod(0o755)
    return stub


def _dst_matrix(scratch: Path, work: Path, npm: Path) -> None:
    calls = [("run", SCRIPT, *flags) for _, flags, _ in STAGES] + [("config", "get", CONFIG_KEY)]
    for index, (env, npmrc, skipped) in enumerate(_DST_MATRIX):
        path = None
        if npmrc is not None:
            path = work / f"project-{index}.npmrc"
            path.write_text(npmrc, encoding="utf-8")
        fake = _FakeNpm()
        report = build_report(str(npm), path, env=env, launch=fake, root=scratch)
        again = build_report(str(npm), path, env=env, launch=_FakeNpm(), root=scratch)
        assert canon(report) == canon(again) and fake.calls == calls
        assert report["hook_skipped_with_success"] is skipped and report["ok"] is (not skipped)
        assert report["returncode"] == (0 if skipped else HOOK_EXIT)
        assert report["hook_ran"] is (not skipped) and report["script_ran"] is skipped
        assert report["ignore_scripts"] == str(skipped).lower()
        assert report["ignore_scripts_env"] == sorted(env)
        assert report["project_npmrc"] is (npmrc is not None)
        assert report["schema"] == SCHEMA and report["npm"] == str(npm)
    assert not any(scratch.iterdir())


def _dst_faults(npm: Path) -> None:
    rng = random.Random(20261207)
    base = ("--json", "--strict", "--npm", str(npm))
    for kind, stages in _DST_RUN_FAULTS:
        stage = rng.choice(stages)
        fake = _FakeNpm(kind, stage)
        code, stdout, stderr = _dst_invoke(base, {}, fake)
        assert code == 2 and not stdout and STAGES[stage][0] in stderr, (kind, stage, stderr)
        assert len(fake.calls) == stage + 1
    for env, stage in (({ENV_KEY: "true"}, 0), ({}, 1)):
        code, stdout, stderr = _dst_invoke(base, env, _FakeNpm("noflags"))
        assert code == 2 and not stdout and STAGES[stage][0] in stderr and "expected" in stderr
    for kind in ("timeout", "oserror", "crash", "garbage"):
        skipped = rng.random() < 0.5
        env = {ENV_KEY: "true"} if skipped else {}
        code, stdout, stderr = _dst_invoke(base, env, _FakeNpm(kind, len(STAGES)))
        report = json.loads(stdout)
        assert code == int(skipped) and not stderr and report["ignore_scripts"] == "unknown"
        assert report["hook_skipped_with_success"] is skipped and stdout == canon(report) + "\n"


def _dst_launch(npm: Path) -> None:
    base = ("--json", "--strict", "--npm", str(npm))
    path = {"PATH": os.defpath}
    code, stdout, stderr = _dst_invoke(base, path)
    report = json.loads(stdout)
    assert code == 0 and not stderr and report["ok"] and report["returncode"] == HOOK_EXIT
    assert report["ignore_scripts"] == "false" and report["ignore_scripts_env"] == []
    code, stdout, stderr = _dst_invoke(base, {**path, ENV_KEY: "true"})
    report = json.loads(stdout)
    assert code == 1 and not stderr and report["hook_skipped_with_success"]
    assert report["returncode"] == 0 and report["ignore_scripts"] == "true"
    assert report["ignore_scripts_env"] == [ENV_KEY]
    code, stdout, stderr = _dst_invoke((*base, "--timeout", "0.05"), {**path, "RS_FAKE_NPM": "hang"})
    assert code == 2 and not stdout and STAGES[0][0] in stderr and "timed out" in stderr


def _dst_cli(work: Path, npm: Path) -> None:
    code, stdout, stderr = _dst_invoke(("--help",), {})
    assert code == 0 and not stderr
    assert all(flag in stdout for flag in ("--json", "--strict", "--out", "--npm", "--npmrc", "--timeout"))
    big = work / "big.npmrc"
    big.write_bytes(b"\n" * (MAX_NPMRC_BYTES + 1))
    plain = work / "plain"
    plain.write_text("#!/bin/sh\n", encoding="ascii")
    for invalid in (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "301"), ("--timeout", "soon"),
        ("--npm", str(work / "missing")), ("--npm", str(plain)), ("--npmrc", str(work / "missing")),
        ("--npmrc", str(big)), ("--bogus",), ("extra",),
    ):
        code, stdout, stderr = _dst_invoke(("--npm", str(npm), *invalid), {}, _FakeNpm())
        assert code == 2 and not stdout and "error:" in stderr, invalid
    selected = ("--npm", str(npm))
    code, stdout, stderr = _dst_invoke(selected, {}, _FakeNpm())
    assert code == 0 and not stderr and stdout.startswith("NOT FOUND:") and f"exited {HOOK_EXIT} " in stdout
    env = {ENV_KEY: "true"}
    code, stdout, stderr = _dst_invoke((*selected, "--strict"), env, _FakeNpm())
    assert code == 1 and not stderr and stdout.startswith("FOUND:") and ENV_KEY in stdout
    code, expected, stderr = _dst_invoke((*selected, "--json"), env, _FakeNpm())
    assert code == 0 and not stderr and expected == canon(json.loads(expected)) + "\n"
    output = work / "nested" / "report.json"
    code, stdout, stderr = _dst_invoke((*selected, "--json", "--strict", "--out", str(output)), env, _FakeNpm())
    assert code == 1 and not stdout and not stderr
    assert output.read_text(encoding="utf-8") == expected
    args = build_parser().parse_args(())
    assert args.npm == "npm" and args.npmrc is None and args.out is None
    assert args.timeout == DEFAULT_TIMEOUT and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="rs-npm-dst-", dir=root) as raw:
        work = Path(raw)
        npm = _dst_stub(work / "bin")
        scratch = work / "scratch"
        scratch.mkdir()
        _dst_matrix(scratch, work, npm)
        with patch("tempfile.tempdir", str(scratch)):
            _dst_faults(npm)
            _dst_launch(npm)
            _dst_cli(work, npm)
            assert not any(scratch.iterdir())


if __name__ == "__main__":
    raise SystemExit(main())
