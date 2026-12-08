from __future__ import annotations

import argparse
import dataclasses
import json
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder, spec, templates
from .rt_common import canon, path_owned
from .spec import TaskContent

SCHEMA = 1
MAX_TASKS = 128
MAX_OUTPUT_CHARS = 4_000_000
DEFAULT_MAX_INSTRUCTION_BYTES = 8192
DEFAULT_MAX_SEED_BYTES = 65536
DEFAULT_MAX_EST_TOKENS = 16384
TOTAL_BASIS = "source_instructions_seed_hidden_gold"


@dataclasses.dataclass(frozen=True)
class Budget:
    max_instruction_bytes: int = DEFAULT_MAX_INSTRUCTION_BYTES
    max_seed_bytes: int = DEFAULT_MAX_SEED_BYTES
    max_est_tokens: int = DEFAULT_MAX_EST_TOKENS

    def validate(self) -> None:
        values = (self.max_instruction_bytes, self.max_seed_bytes, self.max_est_tokens)
        assert all(type(value) is int and value >= 0 for value in values), values


DEFAULT_BUDGET = Budget()


def _size(text: str) -> int:
    assert isinstance(text, str)
    return len(text.encode("utf-8"))


def _tokens(byte_count: int) -> int:
    assert type(byte_count) is int and byte_count >= 0
    return (byte_count + 3) // 4


def _file_stats(files: Mapping[str, str]) -> tuple[int, int]:
    assert len(files) <= spec.MAX_FILES
    return len(files), sum(_size(text) for text in files.values())


def _gold_stats(files: Mapping[str, Mapping[str, str]]) -> tuple[int, int]:
    assert len(files) <= 8
    count = 0
    byte_count = 0
    for seat in sorted(files):
        seat_count, seat_bytes = _file_stats(files[seat])
        count += seat_count
        byte_count += seat_bytes
    return count, byte_count


def _references(content: TaskContent, seat: str) -> list[str]:
    prefixes = content.role_paths.get(seat, ())
    assert len(prefixes) <= 32
    paths = set(content.seed_files) | set(content.gold_files.get(seat, {}))
    return sorted(path for path in paths if path_owned(path, prefixes))


def _mode_report(
    content: TaskContent, mode: str, seat_reports: Mapping[str, Any]
) -> dict[str, Any]:
    assert mode in content.modes
    seats: dict[str, Any] = {}
    for seat in spec.seats_for(content, mode):
        roles = content.seats if mode == "solo" else (seat,)
        body = builder._instruction_body(content, mode, seat)
        rendered = f"{body}\n\n{templates.common_instructions(mode)}"
        paths = sorted({path for role in roles for path in content.role_paths.get(role, ())})
        byte_count = _size(rendered)
        seats[seat] = {
            "instruction_bytes": byte_count,
            "est_tokens": _tokens(byte_count),
            "roles": list(roles),
            "role_paths": paths,
            "referenced_roles": [role for role in roles if seat_reports[role]["referenced"]],
            "unreferenced_roles": [role for role in roles if not seat_reports[role]["referenced"]],
        }
    instruction_bytes = sum(row["instruction_bytes"] for row in seats.values())
    return {
        "instruction_bytes": instruction_bytes,
        "est_tokens": _tokens(instruction_bytes),
        "seats": seats,
    }


def _violations(
    content: TaskContent,
    budget: Budget,
    seat_reports: Mapping[str, Any],
    modes: Mapping[str, Any],
    seed_bytes: int,
    est_tokens: int,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if seed_bytes > budget.max_seed_bytes:
        result.append({
            "kind": "seed_bytes", "actual": seed_bytes, "limit": budget.max_seed_bytes
        })
    if est_tokens > budget.max_est_tokens:
        result.append({
            "kind": "est_tokens", "actual": est_tokens, "limit": budget.max_est_tokens
        })
    for seat in content.seats:
        if not content.instructions.get(seat, "").strip():
            result.append({"kind": "empty_instruction", "seat": seat})
        if not seat_reports[seat]["referenced"]:
            result.append({"kind": "unreferenced_seat", "seat": seat})
    for mode in sorted(modes):
        for seat, row in modes[mode]["seats"].items():
            if row["instruction_bytes"] > budget.max_instruction_bytes:
                result.append({
                    "kind": "instruction_bytes",
                    "mode": mode,
                    "seat": seat,
                    "actual": row["instruction_bytes"],
                    "limit": budget.max_instruction_bytes,
                })
    return result


def measure_content(content: TaskContent, budget: Budget = DEFAULT_BUDGET) -> dict[str, Any]:
    assert isinstance(content, TaskContent)
    budget.validate()
    seed_files, seed_bytes = _file_stats(content.seed_files)
    hidden_files, hidden_bytes = _file_stats(content.hidden_files)
    gold_files, gold_bytes = _gold_stats(content.gold_files)
    seat_reports: dict[str, Any] = {}
    for seat in content.seats:
        references = _references(content, seat)
        seat_reports[seat] = {
            "instruction_bytes": _size(content.instructions.get(seat, "")),
            "role_paths": list(content.role_paths.get(seat, ())),
            "referenced": bool(references),
            "referenced_paths": references,
        }
    modes = {mode: _mode_report(content, mode, seat_reports) for mode in content.modes}
    instruction_bytes = sum(row["instruction_bytes"] for row in seat_reports.values())
    total_bytes = instruction_bytes + seed_bytes + hidden_bytes + gold_bytes
    est_tokens = _tokens(total_bytes)
    violations = _violations(
        content, budget, seat_reports, modes, seed_bytes, est_tokens
    )
    return {
        "name": content.name,
        "title": content.title,
        "instruction_bytes": instruction_bytes,
        "seed_files": seed_files,
        "seed_bytes": seed_bytes,
        "hidden_files": hidden_files,
        "hidden_bytes": hidden_bytes,
        "gold_files": gold_files,
        "gold_bytes": gold_bytes,
        "total_bytes": total_bytes,
        "est_tokens": est_tokens,
        "seats": seat_reports,
        "modes": modes,
        "ok": not violations,
        "violations": violations,
    }


def build_report(
    contents: Sequence[TaskContent], budget: Budget = DEFAULT_BUDGET, task: str | None = None
) -> dict[str, Any]:
    assert 0 < len(contents) <= MAX_TASKS
    budget.validate()
    names = [content.name for content in contents]
    assert len(set(names)) == len(names), names
    if task is not None and task not in names:
        raise ValueError(f"unknown task: {task}; expected one of {', '.join(sorted(names))}")
    selected = [content for content in contents if task is None or content.name == task]
    tasks = [measure_content(content, budget) for content in sorted(selected, key=lambda row: row.name)]
    totals = {
        key: sum(row[key] for row in tasks)
        for key in (
            "instruction_bytes", "seed_files", "seed_bytes", "hidden_files",
            "hidden_bytes", "gold_files", "gold_bytes", "total_bytes",
        )
    }
    violation_count = sum(len(row["violations"]) for row in tasks)
    return {
        "schema": SCHEMA,
        "task": task,
        "budget": dataclasses.asdict(budget),
        "total_basis": TOTAL_BASIS,
        "tasks": tasks,
        "summary": {
            "tasks": len(tasks),
            "violations": violation_count,
            **totals,
            "est_tokens": _tokens(totals["total_bytes"]),
        },
        "ok": violation_count == 0,
    }


def _violation_text(row: Mapping[str, Any]) -> str:
    kind = row["kind"]
    location = ":".join(str(row[key]) for key in ("mode", "seat") if key in row)
    prefix = f"{kind} {location}".rstrip()
    if "actual" in row:
        return f"{prefix}: {row['actual']} > {row['limit']}"
    return prefix


def format_human(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    budget = report["budget"]
    lines = [
        f"Prompt budget: {'OK' if report['ok'] else 'VIOLATIONS'}",
        f"Tasks: {summary['tasks']}; violations: {summary['violations']}; "
        f"source est_tokens: {summary['est_tokens']}",
        f"Limits: seat instruction {budget['max_instruction_bytes']} B; "
        f"seed {budget['max_seed_bytes']} B; task {budget['max_est_tokens']} est_tokens",
    ]
    for task in report["tasks"]:
        lines.extend([
            "",
            f"{task['name']}: instructions {task['instruction_bytes']} B; "
            f"seed {task['seed_files']} files/{task['seed_bytes']} B; "
            f"hidden {task['hidden_files']} files/{task['hidden_bytes']} B; "
            f"gold {task['gold_files']} files/{task['gold_bytes']} B",
            f"  source total {task['total_bytes']} B; est_tokens {task['est_tokens']}; "
            f"{'OK' if task['ok'] else 'VIOLATIONS'}",
        ])
        for mode, mode_row in task["modes"].items():
            lines.append(f"  {mode}:")
            for seat, seat_row in mode_row["seats"].items():
                lines.append(
                    f"    {seat}: {seat_row['instruction_bytes']} B "
                    f"({seat_row['est_tokens']} est_tokens); "
                    f"roles {','.join(seat_row['roles'])}; "
                    f"role paths {len(seat_row['role_paths'])}; "
                    f"unreferenced {len(seat_row['unreferenced_roles'])}"
                )
        for violation in task["violations"]:
            lines.append(f"  violation: {_violation_text(violation)}")
    return "\n".join(lines)


def _nonnegative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify prompt-budget")
    parser.add_argument("--task")
    parser.add_argument("--max-instruction-bytes", type=_nonnegative_int, default=8192)
    parser.add_argument("--max-seed-bytes", type=_nonnegative_int, default=65536)
    parser.add_argument("--max-est-tokens", type=_nonnegative_int, default=16384)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _execute(args: argparse.Namespace, contents: Sequence[TaskContent]) -> int:
    budget = Budget(args.max_instruction_bytes, args.max_seed_bytes, args.max_est_tokens)
    report = build_report(contents, budget, args.task)
    rendered = canon(report) if args.json else format_human(report)
    assert 0 < len(rendered) <= MAX_OUTPUT_CHARS
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, builder.all_contents())
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str], contents: Sequence[TaskContent]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = _execute(build_parser().parse_args(argv), contents)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _fault_content(content: TaskContent) -> TaskContent:
    instructions = {seat: "Implement the role.\n" for seat in content.seats}
    instructions[content.seats[0]] = " \n"
    instructions[content.seats[-1]] = "x" * (DEFAULT_MAX_INSTRUCTION_BYTES + 1)
    role_paths = {seat: (f"missing/{seat}/",) for seat in content.seats}
    return dataclasses.replace(
        content,
        name="prompt-budget-fault",
        instructions=instructions,
        role_paths=role_paths,
        seed_files={"README.md": "s" * DEFAULT_MAX_SEED_BYTES + "\n"},
        gold_files={},
    )


def _check_real(contents: Sequence[TaskContent]) -> dict[str, Any]:
    report = build_report(contents)
    assert canon(report) == canon(build_report(list(reversed(contents))))
    assert report["summary"]["tasks"] == len(contents)
    by_name = {content.name: content for content in contents}
    for row in report["tasks"]:
        content = by_name[row["name"]]
        assert tuple(row["modes"]) == content.modes
        assert row["est_tokens"] == _tokens(row["total_bytes"])
        assert row["seed_files"] == len(content.seed_files)
        assert row["hidden_files"] == len(content.hidden_files)
        for mode in content.modes:
            assert tuple(row["modes"][mode]["seats"]) == spec.seats_for(content, mode)
    return report


def _check_fault(content: TaskContent, root: Path) -> None:
    fault = _fault_content(content)
    report = build_report((fault,))
    kinds = {row["kind"] for row in report["tasks"][0]["violations"]}
    assert kinds == {
        "seed_bytes", "est_tokens", "empty_instruction", "unreferenced_seat",
        "instruction_bytes",
    }
    code, output, errors = _capture(("--strict", "--json"), (fault,))
    assert code == 1 and not errors and json.loads(output)["ok"] is False
    code, _, _ = _capture(("--json",), (fault,))
    assert code == 0
    target = root / "nested" / "budget.json"
    code, output, errors = _capture(("--json", "--out", str(target)), (fault,))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    report = _check_real(contents)
    _check_fault(contents[0], root)
    with redirect_stdout(StringIO()) as output:
        assert main(("--task", contents[0].name, "--json")) == 0
    first = output.getvalue()
    with redirect_stdout(StringIO()) as output:
        assert main(("--task", contents[0].name, "--json")) == 0
    assert first == output.getvalue()
    decoded = json.loads(first)
    assert canon(decoded) + "\n" == first
    assert decoded["tasks"][0]["name"] == contents[0].name
    assert decoded["budget"] == report["budget"]
    code, help_output, help_errors = _capture(("--help",), contents)
    assert code == 0 and "--max-instruction-bytes" in help_output and help_errors == ""
    assert build_parser().parse_args(()).max_est_tokens == DEFAULT_MAX_EST_TOKENS


if __name__ == "__main__":
    raise SystemExit(main())
