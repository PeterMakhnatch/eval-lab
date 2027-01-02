from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import cli, play, records
from ._sim_hub import Violation
from .plan import EFFORTS, KINDS, Fault, Plan

CLI_RULES = (
    "command_prints_its_result", "read_status_follows_the_folder",
    "closed_stream_keeps_the_status", "closed_pipe_is_status_0", "exit_code_is_kept",
)
PACKAGE_PARENT = Path(__file__).absolute().parents[1]
PROCESS_SECONDS = 60
NOTE_HEAD, LEASE_NOTE = cli.NOTE_HEAD, cli.LEASE_NOTE
assert NOTE_HEAD and LEASE_NOTE
TWO_VICTIMS = {"crash": [
    {"seat": "beta", "hang": True, "at_sec": 5}, {"seat": "gamma", "at_sec": 6}],
    "rule": "lease", "lease_sec": 120}
STDOUT_ONLY_PROGRAM = "\n".join((
    "import os, sys",
    "from shorthanded import cli",
    "cli._drop_output = lambda sink: os.dup2(sink, sys.stdout.fileno())",
    "sys.exit(cli.main())",
))


@dataclass(frozen=True)
class Command:
    main: Callable[[list[str]], int] = cli.main
    program: tuple[str, ...] = ("-m", "shorthanded")
    guarded: Callable[[Callable[[], int]], int] = cli.guarded


REAL = Command()


class _ClosedPipe(io.StringIO):
    def write(self, text: str) -> int:
        raise BrokenPipeError


def require(good: bool, invariant: str, detail: object) -> None:
    assert invariant in CLI_RULES
    if not good:
        raise Violation("cli", invariant, str(detail))


def _valid_fault(rng: random.Random, seat: str) -> Fault:
    kind = rng.choice(KINDS)
    timed = rng.random() < 0.5
    some = rng.choice((0.0, 1.0, 0.25, 86_400.0, rng.uniform(0, 86_400)))
    after = None if timed else rng.choice((1, 2, 10_000))
    delay = 0.0 if timed else rng.choice((0.0, 25.0, rng.uniform(0, 500)))
    pause = rng.choice((1.0, 150.0, rng.uniform(1, 999))) if kind == "pause" else 0.0
    back = rng.choice((0.0, 10.0, rng.uniform(0, 999))) if kind == "restart" else None
    return Fault(seat, kind, after, some if timed else None, delay, pause, back)


def valid_plan(rng: random.Random) -> Plan:
    rule = rng.choice(("none", "lock", "lease", "lease", "free"))
    lease = rng.choice((10, 11, 120, rng.randint(10, 80_000))) if rule == "lease" else 0
    beat = rng.choice((0, 1, lease - 1)) if lease else 0
    quiet = rng.choice((0, lease + 1, 86_400)) if beat else 0
    victims = rng.sample(("alpha", "beta", "seat_9", "x-1"), rng.choice((0, 1, 2, 3)))
    return Plan(
        rule, lease, beat, quiet, rng.choice((0, 1, 300, 1000)), rng.choice((0, 7, 2**63 - 1)),
        rule == "none" or rng.random() < 0.5, rng.choice(EFFORTS),
        tuple(_valid_fault(rng, seat) for seat in victims),
    )


def broken_plans(rng: random.Random) -> tuple[object, ...]:
    odd = rng.choice((None, True, "9", -1, 1.5, [], {}, float("nan"), float("inf"), 10**400))
    low = rng.randint(1, 9)
    lease: dict[str, object] = {"rule": "lease", "lease_sec": 120}
    crash: dict[str, object] = {"seat": "beta", "at_sec": 5}
    extra = rng.choice((
        {"pause_sec": 0}, {"pause_sec": 0.5}, {"delay_sec": 0}, {"after_pushes": 1}, {"hang": 1},
        {"seat": "B"},
        {"at_sec": -1}, {"at_sec": float("nan")}, {"restart_after_sec": "1"}, {"text": "x"},
        {"hang": True, "pause_sec": 5}, {"at_sec": None}, {"pause_sec": float("inf")},
    ))
    return (
        odd if not isinstance(odd, dict) else [odd],
        {**lease, rng.choice(("lease_sec", "hb_sec", "hang_sec", "seed")): odd},
        {**lease, "lease_sec": low},
        {**lease, "lease_sec": 5, "hb_sec": 2, "hang_sec": low},
        {**lease, "hb_sec": 120},
        {**lease, "hang_sec": 200},
        {"rule": rng.choice(("none", "lock", "free")), "lease_sec": 30},
        {"rule": "none", "sweep": False},
        {"rule": "open"},
        {**lease, "open": False},
        {**lease, f"key{low}": 1},
        {**lease, "crash": {**crash, **extra}},
        {**lease, "crash": [crash, crash]},
        {**lease, "crash": []},
    )


def _captured(command: Command, argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = command.main(argv)
    return code, out.getvalue(), err.getvalue()


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.split("  ") if cell.strip()]


def _check_plan_files(command: Command, folder: Path) -> int:
    rule = "command_prints_its_result"
    code, out, err = _captured(command, ["--bogus"])
    require((code, out, len(err.splitlines())) == (2, "", 1), rule, (code, out, err))
    plan = folder / "plan.txt"
    for body, noted in ((TWO_VICTIMS, True), ({"rule": "lock"}, False)):
        plan.write_text(json.dumps(body), encoding="utf-8")
        code, out, _ = _captured(command, ["plan", str(plan)])
        require(code == 0 and "Rule text for 24 parts:" in out, rule, (code, out))
        require((NOTE_HEAD in out, LEASE_NOTE in out) == (noted, noted), rule, (body, out))
    plan.write_text(json.dumps(TWO_VICTIMS), encoding="utf-8")
    code, out, _ = _captured(command, ["play", str(plan)])
    held = "Unfinished parts held, each at its own fault, from all shares: "
    require(code == 0 and held in out, rule, (code, out))
    return 4


def _check_results(command: Command, folder: Path) -> int:
    rule = "command_prints_its_result"
    code, out, _ = _captured(command, ["protocol"])
    numbers = [line.split()[0] for line in out.splitlines()[1:]]
    require(code == 0 and numbers == [str(number) for number in range(1, 13)], rule, out)
    code, out, _ = _captured(command, [])
    found: list[dict[str, Any]] = play.controls()
    wanted = [[str(row["rule"]), *(str(cell["text"]) for cell in row["cells"])] for row in found]
    shown = [_cells(line) for line in out.splitlines()]
    require(code == 0 and all(line in shown for line in wanted), rule, (code, out))
    code, out, _ = _captured(command, ["--json"])
    require(code == 0 and len(json.loads(out or "[]")) == 7, rule, (code, out[:200]))
    return 3


def _check_json(command: Command, folder: Path) -> None:
    rule = "command_prints_its_result"
    code, out, err = _captured(command, ["read", str(folder)])
    json_code, text, json_err = _captured(command, ["read", str(folder), "--json"])
    data = json.loads(text or "{}")
    require(json_code == code and set(data) == {"rows", "skipped"}, rule, (json_code, text[:200]))
    require(json_err == err != "", rule, (json_err, err))
    require(records.table(data["rows"], data["skipped"]) + "\n" == out, rule, (data, out))


def _check_folders(command: Command, folder: Path) -> int:
    rule = "read_status_follows_the_folder"
    full, part = folder / "full", folder / "part"
    code, _, err = _captured(command, ["demo", str(full)])
    require(code == 0, rule, (code, err))
    code, out, err = _captured(command, ["read", str(full)])
    require(code == 0 and "12 of 12" in out, rule, (code, out, err))
    part.mkdir()
    first = (full / "demo-01.json").read_bytes()
    (part / "demo-01.json").write_bytes(first)
    (part / "notes.txt").write_text("{", encoding="utf-8")
    (part / "link.txt").symlink_to(full / "demo-02.json")
    code, out, err = _captured(command, ["read", str(part)])
    require((code, err) == (3, "") and "1 of 12" in out, rule, (code, out, err))
    (part / "broken.json").write_text("{", encoding="utf-8")
    code, out, err = _captured(command, ["read", str(part)])
    require(code == 2 and "1 invalid" in out, rule, (code, out, err))
    (part / "broken.json").unlink()
    (part / "link.json").symlink_to(full / "demo-02.json")
    code, out, err = _captured(command, ["read", str(part)])
    linked = code == 2 and "1 of 12" in out and "1 invalid" in out and "link.json" in err
    require(linked, rule, (code, out, err))
    extra = {**json.loads(first), "label": "zz-extra"}
    (part / "extra.json").write_text(json.dumps(extra), encoding="utf-8")
    code, out, err = _captured(command, ["read", str(part)])
    require("1 extra runs" in out and "zz-extra" in err, rule, (code, out, err))
    _check_json(command, part)
    return 8


def _stream_status(
    command: Command, argv: list[str], out: io.StringIO | None, err: io.StringIO | None,
) -> object:
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            return command.main(argv)
        except Exception as error:  # noqa: BLE001
            return repr(error)


def _check_streams(command: Command, folder: Path) -> int:
    missing = ["plan", str(folder / "missing")]
    text = io.StringIO()
    rule = "closed_stream_keeps_the_status"
    got = _stream_status(command, ["protocol"], None, text)
    require((got, text.getvalue()) == (0, ""), rule, (got, text.getvalue()))
    got = _stream_status(command, missing, text, None)
    require((got, text.getvalue()) == (2, ""), rule, (got, text.getvalue()))
    got = _stream_status(command, missing, None, None)
    require(got == 2, rule, got)
    rule = "closed_pipe_is_status_0"
    got = _stream_status(command, ["protocol"], _ClosedPipe(), text)
    require((got, text.getvalue()) == (0, ""), rule, (got, text.getvalue()))
    got = _stream_status(command, missing, _ClosedPipe(), _ClosedPipe())
    require(got == 0, rule, got)
    return 5 + _check_exit_codes(command)


def _exit_with(*code: object) -> int:
    raise SystemExit(*code)


def _check_exit_codes(command: Command) -> int:
    cases: tuple[tuple[tuple[object, ...], int], ...] = (
        ((), 0), ((None,), 0), ((3,), 3), ((True,), 2), (("text",), 2))
    for code, wanted in cases:
        with contextlib.redirect_stdout(io.StringIO()):
            got = command.guarded(functools.partial(_exit_with, *code))
        require(got == wanted, "exit_code_is_kept", (code, got))
    return len(cases)


def _child_env() -> dict[str, str]:
    kept = {key: value for key, value in os.environ.items() if key != "PYTHONSAFEPATH"}
    return {**kept, "PYTHONPATH": str(PACKAGE_PARENT)}


def _on_closed_pipe(argv: list[str], both: bool) -> tuple[int, bytes]:
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run(
            [sys.executable, "-B", *argv], cwd=PACKAGE_PARENT, stdout=write_end,
            env=_child_env(),
            stderr=write_end if both else subprocess.PIPE, timeout=PROCESS_SECONDS, check=False)
    finally:
        os.close(write_end)
    return done.returncode, done.stderr or b""


def _check_processes(command: Command, folder: Path) -> int:
    cases = [
        ([*command.program, "protocol"], False),
        ([*command.program, "read", str(folder / "missing")], True),
        (["-m", "shorthanded.sim", "replay", "3"], False),
    ]
    for argv, both in cases:
        got = _on_closed_pipe(argv, both)
        require(got == (0, b""), "closed_pipe_is_status_0", (argv[-2:], got))
    return len(cases)


def check_commands(command: Command) -> int:
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        steps = _check_plan_files(command, folder) + _check_folders(command, folder)
        steps += _check_results(command, folder)
        steps += _check_streams(command, folder) + _check_processes(command, folder)
    assert steps >= 17
    return steps


def _flushes_no_stdout(argv: list[str]) -> int:
    code = cli._dispatch(argv)
    sys.stdout.flush()
    return code


def _incomplete_is_status_0(argv: list[str]) -> int:
    code = cli.main(argv)
    return 0 if code == 3 else code


def _loses_the_output(argv: list[str]) -> int:
    with contextlib.redirect_stdout(io.StringIO()):
        return cli.main(argv)


@contextlib.contextmanager
def _patched(name: str, value: object) -> Iterator[None]:
    kept = getattr(cli, name)
    setattr(cli, name, value)
    try:
        yield
    finally:
        setattr(cli, name, kept)


def _follows_links(argv: list[str]) -> int:
    with _patched("_listing", lambda path: (sorted(path.glob("*.json")), [])):
        return cli.main(argv)


def _names_no_extra_run(argv: list[str]) -> int:
    with _patched("_extra_lines", lambda result: []):
        return cli.main(argv)


def _prints_no_note(argv: list[str]) -> int:
    with _patched("NOTE_HEAD", ""):
        return cli.main(argv)


def _prints_no_note_text(argv: list[str]) -> int:
    with _patched("LEASE_NOTE", ""):
        return cli.main(argv)


def _hides_read_json_warnings(argv: list[str]) -> int:
    if "--json" not in argv[1:]:
        return cli.main(argv)
    with contextlib.redirect_stderr(io.StringIO()):
        return cli.main(argv)


def _empties_read_json(argv: list[str]) -> int:
    if "--json" not in argv[1:]:
        return cli.main(argv)
    with contextlib.redirect_stdout(io.StringIO()):
        code = cli.main(argv)
    print("{}")
    return code


def _loses_an_empty_exit_code(run: Callable[[], int]) -> int:
    def changed() -> int:
        try:
            return run()
        except SystemExit as stop:
            return stop.code if isinstance(stop.code, int) else 2

    return cli.guarded(changed)


BUGS: tuple[tuple[str, Command], ...] = (
    ("command_output_is_lost", Command(main=_loses_the_output)),
    ("incomplete_table_is_status_0", Command(main=_incomplete_is_status_0)),
    ("flush_with_no_stdout", Command(main=_flushes_no_stdout)),
    ("stderr_stays_on_the_pipe", Command(program=("-c", STDOUT_ONLY_PROGRAM))),
    ("symbolic_link_is_followed", Command(main=_follows_links)),
    ("extra_run_is_not_named", Command(main=_names_no_extra_run)),
    ("hub_note_is_missing", Command(main=_prints_no_note)),
    ("hub_note_has_no_text", Command(main=_prints_no_note_text)),
    ("read_json_hides_warnings", Command(main=_hides_read_json_warnings)),
    ("read_json_is_empty", Command(main=_empties_read_json)),
    ("no_exit_code_is_status_2", Command(guarded=_loses_an_empty_exit_code)),
)
