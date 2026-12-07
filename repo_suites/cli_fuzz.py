from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import cli, cli_parity, store
from .rt_common import canon, sha256_text

SCHEMA = 1
ALLOWED_EXIT_CODES = (0, 1, 2)
FAMILIES = ("root", "argv", "store")
STATE_NAMES = (
    "seeded", "missing", "empty", "garbage", "truncated", "corrupt",
    "directory", "wrong-schema", "empty-schema", "foreign",
)
DEFAULT_CASES = 4
MAX_CASES = 64
MAX_COMMANDS = 128
MAX_PLAN = 16_384
MAX_TOKENS = 6
MAX_SEED = 2**32 - 1
MAX_OUTPUT_CHARS = 4_000_000
MAX_STATE_ENTRIES = 64
CORRUPT_PAGES = 3
CORRUPT_BYTES = 32
ROOT_COMMAND = "<root>"
ROOT_MARK = "<root>"
POISON = "--zz-cli-fuzz"
TRACEBACK_MARK = "Traceback (most recent call last)"
KNOWN_FINDINGS = frozenset({("store", "control-room", "traceback")})
HOSTILE_TOKENS = (
    "", " ", "-", "---", "--=", "-x", "--db", "--db=", "--out", "--json", "--strict", "--seed",
    "--task", "--mode", "--limit", "--sql", "check", "stats", "query", "-1", "0", "nan", "1e999",
    "9" * 40, "a\x00b", "\u00fc\u00f1\u00ef\U0001f4a5", "A" * 4096, "../" * 8 + "etc/passwd",
    "@response-file", "'; DROP TABLE runs; --",
)
ROOT_ARGVS: tuple[tuple[str, ...], ...] = ((), ("",), (POISON,), (" generate",))
STORE_COMMANDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("store", ("stats",)),
    ("store", ("query", "--sql", "SELECT COUNT(*) FROM runs")),
    ("store", ("search", "completed")),
    ("store", ("leaderboard",)),
    ("store", ("diff", "run-solo", "run-team")),
    ("store", ("reliability",)),
    ("store", ("models",)),
    ("store", ("cross-audit",)),
    ("audit-digest", ()),
    ("budget", ()),
    ("compare", ("--a", "solo", "--b", "team")),
    ("compare-models", ("--a", "model-a", "--b", "model-b")),
    ("control-room", ("--out", "{out}/control-room.html")),
    ("coord-graph", ()),
    ("cost-forecast", ()),
    ("coverage-matrix", ()),
    ("diff-runs", ("--run-a", "run-solo", "--run-b", "run-team")),
    ("doctor", ()),
    ("drift", ()),
    ("econ", ()),
    ("eval-snapshot", ("--out-dir", "{out}/snapshot")),
    ("export-data", ("--out-dir", "{out}/export")),
    ("failure-taxonomy", ()),
    ("flaky", ()),
    ("health", ()),
    ("index-verify", ("--runs-dir", "{runs}")),
    ("matrix", ()),
    ("outliers", ()),
    ("prune", ("--keep-latest", "5")),
    ("regressions", ("--baseline-mode", "solo", "--candidate-mode", "team")),
    ("retention-plan", ("--runs-dir", "{runs}")),
    ("search", ("--query", "completed")),
    ("seat-stats", ()),
    ("sla-report", ()),
    ("trace-diff", ("--run-a", "run-solo", "--run-b", "run-team")),
    ("triage", ()),
    ("wal-verify", ()),
)
STATE_SCRIPTS = {
    "wrong-schema": "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version','999')",
    "foreign": "CREATE TABLE runs(run_key); INSERT INTO runs VALUES (NULL)",
}
Entry = Callable[[list[str]], Any]
Case = tuple[str, str, int, str, tuple[str, ...]]


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert low <= high
    message = f"must be an integer from {low} to {high}"

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(message) from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cli_fuzz",
        description="Drive every repo_suites subcommand with seeded malformed arguments and store "
                    "states. Each case must exit 0, 1 or 2 without a traceback.",
    )
    parser.add_argument("--seed", type=_bounded_int(0, MAX_SEED), default=0)
    parser.add_argument("--cases", type=_bounded_int(1, MAX_CASES), default=DEFAULT_CASES,
                        help="malformed argument vectors per subcommand")
    parser.add_argument("--family", choices=(*FAMILIES, "all"), default="all")
    parser.add_argument("--command", help="fuzz only this subcommand")
    parser.add_argument("--no-baseline", action="store_true",
                        help="report the known findings as failures")
    parser.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _rng(seed: int, *scope: object) -> random.Random:
    assert type(seed) is int and 0 <= seed <= MAX_SEED
    return random.Random(":".join(str(part) for part in (seed, *scope)))


def _commands() -> tuple[str, ...]:
    commands = ("generate", *sorted(cli.MODULES))
    assert 0 < len(commands) <= MAX_COMMANDS and len(set(commands)) == len(commands)
    assert all(command in commands for command, _ in STORE_COMMANDS)
    return commands


def _state_paths(root: Path) -> dict[str, Path]:
    return {name: root / "states" / f"{name}.db" for name in STATE_NAMES}


def _build_states(root: Path, seed: int) -> None:
    paths = _state_paths(root)
    fixture = root / "fixture"
    fixture.mkdir()
    (root / "out").mkdir()
    (root / "states").mkdir()
    data = cli_parity._seed_db(fixture).read_bytes()
    size = int.from_bytes(data[16:18], "big")
    assert 512 <= size <= 32768 and len(data) % size == 0
    assert len(data) // size >= 2 * CORRUPT_PAGES
    rng = _rng(seed, "states")
    paths["seeded"].write_bytes(data)
    paths["empty"].write_bytes(b"")
    paths["garbage"].write_bytes(rng.randbytes(rng.randrange(1, 4096)))
    paths["truncated"].write_bytes(data[: rng.randrange(1, len(data) // 2)])
    damaged = bytearray(data)
    for page in rng.sample(range(len(data) // size), CORRUPT_PAGES):
        damaged[page * size: page * size + CORRUPT_BYTES] = rng.randbytes(CORRUPT_BYTES)
    paths["corrupt"].write_bytes(damaged)
    paths["directory"].mkdir()
    for name, script in STATE_SCRIPTS.items():
        with closing(sqlite3.connect(paths[name])) as conn, conn:
            conn.executescript(script)
    with closing(sqlite3.connect(paths["empty-schema"])) as conn, conn:
        store._init_db(conn)
    present = {path.name for path in (root / "states").iterdir()}
    assert present == {path.name for name, path in paths.items() if name != "missing"}


def _signature(states: Path) -> list[tuple[str, int, int, int]]:
    with os.scandir(states) as scan:
        stats = [(entry.name, entry.stat(follow_symlinks=False)) for entry in scan]
    assert len(stats) <= MAX_STATE_ENTRIES
    return sorted((name, stat.st_mode, stat.st_size, stat.st_mtime_ns) for name, stat in stats)


def _hostile_argv(rng: random.Random, head: str, index: int, pool: Sequence[str]) -> tuple[str, ...]:
    assert index >= 0 and "--" not in pool
    poison = f"{POISON}-{rng.randrange(1 << 16):04x}"
    tokens = [] if index == 0 else [rng.choice(pool) for _ in range(rng.randrange(MAX_TOKENS))]
    tokens.insert(rng.randrange(len(tokens) + 1), poison)
    return (head, *tokens)


def _root_cases(seed: int, cases: int, commands: Sequence[str], pool: Sequence[str]) -> list[Case]:
    plan: list[Case] = [
        ("root", ROOT_COMMAND, index, "", argv) for index, argv in enumerate(ROOT_ARGVS)
    ]
    for index in range(len(ROOT_ARGVS), len(ROOT_ARGVS) + cases):
        rng = _rng(seed, "root", index)
        head = rng.choice(commands).upper()
        assert head not in commands
        plan.append(("root", ROOT_COMMAND, index, "", _hostile_argv(rng, head, index, pool)))
    return plan


def _argv_cases(seed: int, cases: int, commands: Sequence[str], pool: Sequence[str]) -> list[Case]:
    return [
        ("argv", command, index, "",
         _hostile_argv(_rng(seed, "argv", command, index), command, index, pool))
        for command in commands
        for index in range(cases)
    ]


def _store_cases(root: Path, command: str | None) -> list[Case]:
    paths = _state_paths(root)
    runs, out = root / "fixture" / "fixture-runs", root / "out"
    plan: list[Case] = []
    for row, (name, extra) in enumerate(STORE_COMMANDS):
        if command is not None and name != command:
            continue
        args = tuple(arg.format(runs=runs, out=out) for arg in extra)
        for column, state in enumerate(STATE_NAMES):
            index = row * len(STATE_NAMES) + column
            plan.append(("store", name, index, state, (name, *args, "--db", str(paths[state]))))
    return plan


def plan_cases(
    root: Path, seed: int = 0, cases: int = DEFAULT_CASES, family: str = "all",
    command: str | None = None,
) -> list[Case]:
    assert isinstance(root, Path)
    if type(seed) is not int or not 0 <= seed <= MAX_SEED:
        raise ValueError(f"seed must be an integer from 0 to {MAX_SEED}")
    if type(cases) is not int or not 0 < cases <= MAX_CASES:
        raise ValueError(f"cases must be an integer from 1 to {MAX_CASES}")
    if family not in (*FAMILIES, "all"):
        raise ValueError(f"unknown family: {family}")
    commands = _commands()
    if command is not None and command not in commands:
        raise ValueError(f"unknown command: {command}; expected one of {', '.join(commands)}")
    selected = FAMILIES if family == "all" else (family,)
    pool = (*HOSTILE_TOKENS, *(str(path) for path in _state_paths(root).values()))
    plan: list[Case] = []
    if "root" in selected and command is None:
        plan.extend(_root_cases(seed, cases, commands, pool))
    if "argv" in selected:
        plan.extend(_argv_cases(seed, cases, commands if command is None else (command,), pool))
    if "store" in selected:
        plan.extend(_store_cases(root, command))
    if not plan:
        raise ValueError("no fuzz cases match the family and command filters")
    assert len(plan) <= MAX_PLAN
    return plan


def _run_case(entry: Entry, argv: Sequence[str]) -> tuple[Any, str, str]:
    stdout, stderr = StringIO(), StringIO()
    crash = ""
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = entry(list(argv))
        except SystemExit as exc:
            code = 0 if exc.code is None else exc.code if type(exc.code) is int else 1
        except Exception as exc:
            code, crash = None, type(exc).__name__
    text = stdout.getvalue() + stderr.getvalue()
    assert len(text) <= MAX_OUTPUT_CHARS
    return code, crash, text


def _kinds(family: str, code: Any, crash: str, text: str) -> list[str]:
    assert family in FAMILIES
    kinds = []
    if crash or TRACEBACK_MARK in text:
        kinds.append("traceback")
    if not crash and (type(code) is not int or code not in ALLOWED_EXIT_CODES):
        kinds.append("exit-code")
    if family != "store" and type(code) is int and code == 0:
        kinds.append("accepted")
    return kinds


def _execute(entry: Entry, plan: Sequence[Case], states: Path) -> list[dict[str, Any]]:
    assert 0 < len(plan) <= MAX_PLAN
    rows = []
    watched = any(case[0] == "store" for case in plan)
    seen = _signature(states) if watched else []
    for family, command, index, state, argv in plan:
        code, crash, text = _run_case(entry, argv)
        kinds = _kinds(family, code, crash, text)
        after = _signature(states) if watched else seen
        if after != seen:
            kinds.append("mutated-store")
        seen = after
        valid = type(code) is int
        rows.append({
            "family": family, "command": command, "index": index, "state": state,
            "argv": argv, "exit_code": code if valid else None,
            "outcome": "crash" if crash else str(code) if valid else "invalid",
            "detail": crash or ("" if valid else type(code).__name__), "kinds": kinds,
        })
    assert len(rows) == len(plan)
    return rows


def _count(table: dict[str, dict[str, int]], key: str, outcome: str) -> None:
    bucket = table.setdefault(key, {})
    bucket[outcome] = bucket.get(outcome, 0) + 1


def _tally(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    families: dict[str, dict[str, int]] = {}
    states: dict[str, dict[str, int]] = {}
    outcomes: dict[str, dict[str, int]] = {}
    flagged: dict[str, int] = {}
    for row in rows:
        _count(families, row["family"], row["outcome"])
        _count(outcomes, row["command"], row["outcome"])
        if row["state"]:
            _count(states, row["state"], row["outcome"])
        flagged[row["command"]] = flagged.get(row["command"], 0) + bool(row["kinds"])
    by_command = [
        {"command": command, "cases": sum(counts.values()), "outcomes": counts,
         "flagged_cases": flagged[command]}
        for command, counts in sorted(outcomes.items())
    ]
    return {"families": families, "states": states, "by_command": by_command}


def _report(
    rows: Sequence[Mapping[str, Any]], root: Path, seed: int, cases: int, baseline: bool
) -> dict[str, Any]:
    prefix = str(root)
    shown = [[arg.replace(prefix, ROOT_MARK) for arg in row["argv"]] for row in rows]
    findings: list[dict[str, Any]] = []
    known: list[dict[str, Any]] = []
    for row, argv in zip(rows, shown, strict=True):
        for kind in row["kinds"]:
            listed = baseline and (row["family"], row["command"], kind) in KNOWN_FINDINGS
            (known if listed else findings).append({
                "family": row["family"], "command": row["command"], "index": row["index"],
                "state": row["state"], "kind": kind, "exit_code": row["exit_code"],
                "detail": row["detail"], "argv": argv,
            })
    report: dict[str, Any] = {
        "schema": SCHEMA, "ok": not findings, "seed": seed, "cases_per_command": cases,
        "case_count": len(rows), "argv_sha256": sha256_text(canon(shown)),
        **_tally(rows), "findings": findings, "known_findings": known,
    }
    assert sum(row["cases"] for row in report["by_command"]) == len(rows)
    return report


def fuzz(
    root: Path, seed: int = 0, cases: int = DEFAULT_CASES, family: str = "all",
    command: str | None = None, baseline: bool = True, entry: Entry | None = None,
) -> dict[str, Any]:
    plan = plan_cases(root, seed, cases, family, command)
    root.mkdir(parents=True, exist_ok=True)
    if any(case[0] == "store" for case in plan):
        _build_states(root, seed)
    rows = _execute(cli.main if entry is None else entry, plan, root / "states")
    return _report(rows, root, seed, cases, baseline)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} ok={report['ok']} seed={report['seed']} "
        f"cases_per_command={report['cases_per_command']} case_count={report['case_count']} "
        f"rows={len(report['by_command'])} findings={len(report['findings'])} "
        f"known_findings={len(report['known_findings'])} argv_sha256={report['argv_sha256']}"
    ]
    for label, key in (("family", "families"), ("state", "states")):
        for name, counts in report[key].items():
            tallies = " ".join(f"{outcome}={count}" for outcome, count in sorted(counts.items()))
            lines.append(f"{label}={name} {tallies}")
    for label, key in (("FAIL", "findings"), ("KNOWN", "known_findings")):
        for finding in report[key]:
            lines.append(
                f"{label} {finding['family']} {finding['command']}[{finding['index']}] "
                f"kind={finding['kind']} state={finding['state'] or 'none'} "
                f"exit={finding['exit_code']} detail={finding['detail'] or 'none'} "
                f"argv={canon(finding['argv'])}"
            )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _run_cli(args: argparse.Namespace, root: Path, entry: Entry) -> int:
    report = fuzz(
        root, seed=args.seed, cases=args.cases, family=args.family, command=args.command,
        baseline=not args.no_baseline, entry=entry,
    )
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-cli-fuzz-") as temporary:
            return _run_cli(args, Path(temporary), cli.main)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_faulty_entry(argv: list[str]) -> Any:
    command = argv[0] if argv else ""
    if command == "analyze":
        raise RuntimeError("injected crash")
    if command == "audit":
        return 7
    if command == "blame":
        print(TRACEBACK_MARK + ":", file=sys.stderr)
        return 1
    if command == "budget":
        raise SystemExit("injected fatal message")
    if command == "compare":
        return 0
    if command == "doctor":
        raise SystemExit(None)
    if command == "drift":
        return "2"
    if command == "econ":
        raise SystemExit(64)
    return 2


def _dst_store_entry(missing: Path) -> Entry:
    def entry(argv: list[str]) -> Any:
        if argv[0] == "control-room":
            raise sqlite3.DatabaseError("injected store fault")
        if argv[0] == "health" and argv[-1].endswith("seeded.db"):
            missing.write_bytes(b"created by a faulty command")
        return 2

    return entry


def _dst_real(root: Path) -> dict[str, Any]:
    commands = _commands()
    report = fuzz(root / "run-a", seed=0, cases=2)
    assert report["ok"] and not report["findings"], report["findings"]
    assert all(
        (row["family"], row["command"], row["kind"]) in KNOWN_FINDINGS
        for row in report["known_findings"]
    )
    rows = {row["command"]: row for row in report["by_command"]}
    assert set(rows) == {ROOT_COMMAND, *commands}
    assert all(rows[command]["cases"] >= 2 for command in commands)
    assert rows[ROOT_COMMAND]["cases"] == len(ROOT_ARGVS) + 2
    assert report["case_count"] == sum(row["cases"] for row in rows.values())
    assert report["families"]["root"] == {"2": len(ROOT_ARGVS) + 2}
    assert "0" not in report["families"]["argv"]
    assert sum(report["families"]["argv"].values()) == 2 * len(commands)
    assert tuple(report["states"]) == STATE_NAMES
    assert report["states"]["seeded"] == {"0": len(STORE_COMMANDS)}
    assert all(sum(counts.values()) == len(STORE_COMMANDS) for counts in report["states"].values())
    assert str(root) not in canon(report)
    return report


def _dst_determinism(root: Path, full: Mapping[str, Any]) -> None:
    first = plan_cases(root / "plan", seed=7, cases=3)
    assert first == plan_cases(root / "plan", seed=7, cases=3)
    other = plan_cases(root / "plan", seed=8, cases=3)
    assert len(first) == len(other) and first != other
    assert all(sum(arg.startswith(POISON) for arg in case[4]) == 1 for case in first if case[0] == "argv")
    assert all(case[0] != "argv" or case[2] > 0 or len(case[4]) == 2 for case in first)
    replay = fuzz(root / "run-b", seed=0, cases=2, command="store")
    assert replay["ok"] and [row["command"] for row in replay["by_command"]] == ["store"]
    expected = next(row for row in full["by_command"] if row["command"] == "store")
    assert replay["by_command"][0] == expected
    assert replay["case_count"] == 2 + 8 * len(STATE_NAMES)
    argv_a = fuzz(root / "argv-a", seed=5, cases=3, family="argv", command="sim")
    argv_b = fuzz(root / "argv-b", seed=5, cases=3, family="argv", command="sim")
    argv_c = fuzz(root / "argv-c", seed=6, cases=3, family="argv", command="sim")
    assert canon(argv_a) == canon(argv_b) and argv_a["families"] == {"argv": {"2": 3}}
    assert argv_a["argv_sha256"] != argv_c["argv_sha256"] and not argv_a["states"]


def _dst_faults(root: Path) -> None:
    report = fuzz(root / "faults", cases=1, family="argv", entry=_dst_faulty_entry)
    found = [(row["command"], row["kind"], row["exit_code"], row["detail"]) for row in report["findings"]]
    assert found == [
        ("analyze", "traceback", None, "RuntimeError"), ("audit", "exit-code", 7, ""),
        ("blame", "traceback", 1, ""), ("compare", "accepted", 0, ""),
        ("doctor", "accepted", 0, ""), ("drift", "exit-code", None, "str"),
        ("econ", "exit-code", 64, ""),
    ], found
    counts = report["families"]["argv"]
    assert not report["ok"] and not report["known_findings"]
    assert counts["crash"] == counts["invalid"] == counts["7"] == counts["64"] == 1
    assert counts["0"] == counts["1"] == 2 and counts["2"] == report["case_count"] - 8
    text = format_text(report)
    assert text.count("\nFAIL ") == 7 and "kind=traceback state=none exit=None detail=RuntimeError" in text
    store_root = root / "store-faults"
    entry = _dst_store_entry(_state_paths(store_root)["missing"])
    report = fuzz(store_root, family="store", entry=entry)
    assert [(row["command"], row["kind"], row["state"]) for row in report["findings"]] == [
        ("health", "mutated-store", "seeded")
    ]
    assert not report["ok"] and len(report["known_findings"]) == len(STATE_NAMES)
    assert all(row["detail"] == "DatabaseError" for row in report["known_findings"])
    assert "KNOWN store control-room[" in format_text(report)
    entry = _dst_store_entry(root / "unused")
    report = fuzz(root / "no-baseline", family="store", command="control-room", baseline=False, entry=entry)
    assert not report["ok"] and not report["known_findings"]
    assert [row["state"] for row in report["findings"]] == list(STATE_NAMES)


def _decode(output: str) -> dict[str, Any]:
    value = cli_parity._decode_canonical(output)
    assert isinstance(value, dict)
    return value


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--seed", "--cases", "--json", "--strict", "--out"))
    rejected = (
        ("--cases", "0"), ("--cases", "65"), ("--seed", "-1"), ("--seed", "x"), ("--seed",),
        ("--family", "bogus"), ("--command", "not-a-command"), ("--family", "root", "--command", "sim"),
        ("--family", "store", "--command", "sim"), (POISON,),
    )
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    selected = ("--command", "health", "--cases", "1", "--seed", "3")
    code, output, errors = _capture(lambda: main((*selected, "--json", "--strict")))
    report = _decode(output)
    assert code == 0 and errors == ""
    assert report["ok"] and report["seed"] == 3 and report["case_count"] == 1 + len(STATE_NAMES)
    assert report["states"]["seeded"] == {"0": 1}
    target = root / "nested" / "cli-fuzz.txt"
    code, output, errors = _capture(lambda: main((*selected, "--family", "argv", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8").startswith("schema=1 ok=True seed=3 ")
    faulty = ("--family", "argv", "--cases", "1", "--command", "audit", "--json")
    args = build_parser().parse_args((*faulty, "--strict"))
    code, output, errors = _capture(lambda: _run_cli(args, root / "strict", _dst_faulty_entry))
    assert code == 1 and errors == "" and not _decode(output)["ok"]
    args = build_parser().parse_args(faulty)
    code, output, errors = _capture(lambda: _run_cli(args, root / "lenient", _dst_faulty_entry))
    assert code == 0 and errors == "" and _decode(output)["findings"][0]["exit_code"] == 7
    args = build_parser().parse_args(())
    assert args.seed == 0 and args.cases == DEFAULT_CASES and args.family == "all"
    assert args.command is None and args.out is None
    assert not (args.no_baseline or args.strict or args.json)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    full = _dst_real(root)
    _dst_determinism(root, full)
    _dst_faults(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
