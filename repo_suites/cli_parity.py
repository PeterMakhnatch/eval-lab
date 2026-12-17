from __future__ import annotations

import argparse
import importlib
import json
import random
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import cli
from .rt_common import GENESIS, canon, make_row

MAX_MODULES = 64
MAX_OUTPUT_CHARS = 4_000_000
UNKNOWN_COMMAND = "__cli_parity_unknown__"
_JSON_COMMANDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "store": ("store", ("stats",)),
    "health": ("verify", ("health",)),
    "economics": ("verify", ("econ",)),
    "doctor": ("verify", ("doctor", "--json")),
    "matrix": ("verify", ("matrix", "--json")),
    "compare": ("verify", ("compare", "--a", "solo", "--b", "team")),
    "triage": ("verify", ("triage", "--json")),
    "regressions": (
        "verify",
        ("regressions", "--baseline-mode", "solo", "--candidate-mode", "team", "--json"),
    ),
}


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    assert 0 < len(argv) <= 32
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        result = cli.main(list(argv))
    output, errors = stdout.getvalue(), stderr.getvalue()
    assert len(output) <= MAX_OUTPUT_CHARS and len(errors) <= MAX_OUTPUT_CHARS
    return result, output, errors


def _decode_canonical(output: str) -> Any:
    assert 0 < len(output) <= MAX_OUTPUT_CHARS and output.endswith("\n")
    value = json.loads(output)
    assert canon(value) + "\n" == output
    return value


def _help_row(prefix: tuple[str, ...], module_name: str) -> dict[str, Any]:
    assert prefix and module_name
    module = importlib.import_module("." + module_name, cli.__package__)
    assert callable(getattr(module, "main", None))
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            result = cli.main([*prefix, "--help"])
        except SystemExit as exc:
            result = exc.code
    assert type(result) is int
    output, errors = stdout.getvalue(), stderr.getvalue()
    assert len(output) <= MAX_OUTPUT_CHARS and len(errors) <= MAX_OUTPUT_CHARS
    clean = result == 0 and bool(output.strip()) and not errors
    return {
        "command": " ".join(prefix),
        "module": module_name,
        "help_exit": result,
        "ok": clean,
    }


def _unknown_row() -> dict[str, Any]:
    result, output, errors = _capture([UNKNOWN_COMMAND])
    assert result == 2 and output == ""
    assert errors == f"error: unknown command: {UNKNOWN_COMMAND}\n"
    return {"command": UNKNOWN_COMMAND, "exit_code": result}


def _write_run(run_dir: Path, label: str, mode: str, reward: int) -> None:
    assert label and mode in ("solo", "team") and reward in (0, 1)
    seats = ("solo",) if mode == "solo" else ("seat-a", "seat-b")
    run_dir.mkdir(parents=True, exist_ok=True)
    start = make_row(GENESIS, 1, 1.0, "world_started", None, {
        "task": "alpha", "mode": mode, "base": "0" * 40, "seats": list(seats),
    })
    end = make_row(
        start["entry_hash"], 2, 11.0 if mode == "solo" else 21.0, "world_closed", None, {}
    )
    (run_dir / "events.jsonl").write_text(canon(start) + "\n" + canon(end) + "\n", encoding="utf-8")
    summary = {
        "label": label,
        "reward": reward,
        "seat_models": {seat: "model-a" for seat in seats},
    }
    (run_dir / "summary.json").write_text(canon(summary), encoding="utf-8")
    for index, seat in enumerate(seats):
        assert 0 <= index < len(seats) <= 2
        event = {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": f"{label} completed",
                "usage": {"input": 40 + index * 10, "output": 20},
            },
        }
        (run_dir / f"{seat}.stdout.log").write_text(canon(event) + "\n", encoding="utf-8")


def _seed_db(root: Path) -> Path:
    runs = root / "fixture-runs"
    _write_run(runs / "solo", "run-solo", "solo", 1)
    _write_run(runs / "team", "run-team", "team", 0)
    by_run: dict[str, Any] = {}
    for label, verdict in (("run-solo", "pass"), ("run-team", "reject")):
        by_run[label] = {
            judge: {
                "verdict": verdict,
                "reason": "seeded",
                "citations": [],
                "citation_check": {
                    "accepted": True,
                    "verified_citations": [],
                    "rejected_citations": [],
                },
            }
            for judge in ("judge-a", "judge-b")
        }
    audits = root / "fixture-audits.json"
    audits.write_text(canon({"by_run": by_run}), encoding="utf-8")
    db = root / "cli-parity.db"
    result, output, errors = _capture([
        "store", "ingest", str(runs), "--db", str(db), "--audits", str(audits),
    ])
    assert result == 0 and errors == ""
    ingested = _decode_canonical(output)
    assert isinstance(ingested, dict) and ingested["runs_ingested"] == 2
    assert ingested["audits_ingested"] == 4 and db.is_file()
    return db


def _json_row(name: str, db: Path) -> dict[str, Any]:
    assert name in _JSON_COMMANDS
    command, extra = _JSON_COMMANDS[name]
    result, output, errors = _capture([command, *extra, "--db", str(db)])
    assert result == 0 and errors == "", (name, result, errors)
    value = _decode_canonical(output)
    assert isinstance(value, dict), name
    return {
        "name": name,
        "command": command,
        "exit_code": result,
        "bytes": len(output.encode("utf-8")),
        "keys": sorted(value),
    }


def verify_cli_parity(root: Path) -> dict[str, Any]:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    points = cli.entry_points()
    assert 0 < len(points) <= MAX_MODULES
    modules = [_help_row(prefix, module) for prefix, module in points]
    unknown = _unknown_row()
    db = _seed_db(root)
    json_rows = [_json_row(name, db) for name in sorted(_JSON_COMMANDS)]
    assert len(modules) == len(points) and len(json_rows) == len(_JSON_COMMANDS)
    return {
        "ok": all(row["ok"] for row in modules),
        "root": str(root),
        "modules": modules,
        "unknown": unknown,
        "json": json_rows,
    }


def format_cli_parity_md(report: Mapping[str, Any]) -> str:
    assert isinstance(report["ok"], bool)
    lines = [
        "# CLI parity",
        "",
        f"Status: {'ok' if report['ok'] else 'failed'}.",
        "",
        "| Command | Module | Help exit |",
        "| --- | --- | ---: |",
    ]
    for row in report["modules"]:
        lines.append(f"| {row['command']} | {row['module']} | {row['help_exit']} |")
    unknown = report["unknown"]
    lines.extend([
        "",
        f"Unknown subcommand `{unknown['command']}` exits {unknown['exit_code']}.",
        "",
        "| JSON contract | CLI command | Exit | Bytes |",
        "| --- | --- | ---: | ---: |",
    ])
    for row in report["json"]:
        lines.append(
            f"| {row['name']} | {row['command']} | {row['exit_code']} | {row['bytes']} |"
        )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.cli_parity")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--root", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.root is not None:
            report = verify_cli_parity(args.root)
        else:
            with tempfile.TemporaryDirectory(prefix="cli-parity-") as raw:
                report = verify_cli_parity(Path(raw))
        rendered = canon(report) if args.json else format_cli_parity_md(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        _parser().error(str(exc))
    return 0 if report["ok"] else 1


def _help_simulation(seed: int) -> None:
    rng = random.Random(seed)
    entries = [list(prefix) for prefix, _ in cli.entry_points()] + [["generate"]]
    assert 1 < len(entries) <= MAX_MODULES + 1
    rng.shuffle(entries)
    for args in entries:
        code, out, err = _capture(["help", *args])
        direct, problems = StringIO(), StringIO()
        with redirect_stdout(direct), redirect_stderr(problems):
            try:
                original = cli.main([*args, "--help"])
            except SystemExit as exc:
                original = exc.code
        assert original == code and out == direct.getvalue() and err == problems.getvalue(), (seed, args)
    wrong = f"unknown-{rng.getrandbits(48):012x}"
    for args in ([wrong], ["verify", wrong], ["verify", "compare", "--db", wrong], ["run", "--task", wrong]):
        code, out, err = _capture(["help", *args])
        assert code == 2 and not out and err.startswith("error: unknown command"), (seed, args)
    assert _capture(["help"]) == _capture(["--help"])
    assert "handoff-audit" in cli.OFFLINE and "review-impact" in cli.CONTAINER and "review-trace" in cli.CONTAINER


def run_dst(root: Path) -> None:
    _help_simulation(2026121706)
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    report = verify_cli_parity(root / "direct")
    assert isinstance(report["ok"], bool) and len(report["modules"]) == len(cli.entry_points())
    assert report["ok"] == all(row["ok"] for row in report["modules"])
    assert [row["name"] for row in report["json"]] == sorted(_JSON_COMMANDS)
    assert all(row["exit_code"] == 0 for row in report["json"])
    assert report["unknown"]["exit_code"] == 2
    expected = 0 if report["ok"] else 1
    rendered = format_cli_parity_md(report)
    assert rendered.startswith("# CLI parity\n") and "| economics | verify | 0 |" in rendered
    with redirect_stdout(StringIO()) as output:
        assert main(["--root", str(root / "json"), "--json"]) == expected
    cli_report = _decode_canonical(output.getvalue())
    assert cli_report["ok"] == report["ok"] and len(cli_report["json"]) == len(_JSON_COMMANDS)
    target = root / "nested" / "parity.md"
    with redirect_stdout(StringIO()) as output:
        assert main(["--root", str(root / "markdown"), "--out", str(target)]) == expected
    assert output.getvalue() == "" and target.read_text(encoding="utf-8").startswith("# CLI parity\n")
    with redirect_stdout(StringIO()) as output:
        assert main(["--json"]) == expected
    assert _decode_canonical(output.getvalue())["ok"] == report["ok"]


if __name__ == "__main__":
    raise SystemExit(main())
