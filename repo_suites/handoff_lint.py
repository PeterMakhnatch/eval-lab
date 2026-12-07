from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Any, TypedDict
from unittest.mock import patch

from . import builder, spec
from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_SUITES = 128
MAX_TASKS = 128
MAX_FIELDS = 128
ID = r"[a-z][a-z0-9_-]{0,63}"
ID_RE = re.compile(ID + r"\Z")
DONE_RE = re.compile(rf"(?:rs task done ({ID})\b|(?:complete|mark) `({ID})`)", re.I)
WAIT_RE = re.compile(rf"(?:wait for\s+`({ID})`|--needs\s+`?({ID})\b)", re.I)
RESULT_RE = re.compile(rf"rs task done ({ID})\s+[^`\n]*?--result\s+'([^'\n]*)'")
NOTE_RE = re.compile(rf"rs send ({ID})\s+'([^'\n]*)'\s+--kind contract\b")
FIELDS_RE = re.compile(r"\bfields?\s+((?:`[a-z_]+`(?:\s*(?:,|and)\s*)?)+)")
ASSIGN_RE = re.compile(r"`([a-z_]+)`\s*=")
DIGEST_RE = re.compile(r"(?<![a-fA-F0-9])[a-fA-F0-9]{64}(?![a-fA-F0-9])")


class Finding(TypedDict):
    task: str
    code: str
    location: str


class Report(TypedDict):
    schema: int
    ok: bool
    suites_checked: int
    handoffs_checked: int
    findings_count: int
    findings: list[Finding]


class Lint:
    def __init__(self, task: str) -> None:
        self.task = task
        self.findings: list[Finding] = []

    def fail(self, code: str, location: str) -> None:
        self.findings.append({"task": self.task, "code": code, "location": location})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.handoff_lint",
        description="Lint team handoff schemas, seat instructions and private answer exposure.",
    )
    parser.add_argument("--task", help="lint only this suite name")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if findings exist")
    parser.add_argument("--out", type=Path, help="also write the report to this path")
    return parser


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _schemas(lint: Lint, raw: Any) -> dict[str, set[str]]:
    if not isinstance(raw, Mapping) or len(raw) > MAX_TASKS:
        lint.fail("invalid-schemas", "hub.tasks.schemas")
        return {}
    result: dict[str, set[str]] = {}
    for task, fields in raw.items():
        if not _valid_id(task):
            lint.fail("invalid-task-id", "hub.tasks.schemas")
            continue
        if (not isinstance(fields, (list, tuple)) or not 0 < len(fields) <= MAX_FIELDS
                or not all(_valid_id(field) for field in fields) or len(set(fields)) != len(fields)):
            lint.fail("invalid-fields", task)
            continue
        result[task] = set(fields)
    return result


def _seed_tasks(lint: Lint, raw: Any, seats: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, list) or len(raw) > MAX_TASKS:
        lint.fail("invalid-seed-tasks", "hub.tasks.seed")
        return {}
    tasks: dict[str, tuple[str, ...]] = {}
    for row in raw:
        if not isinstance(row, Mapping) or not _valid_id(row.get("id")):
            lint.fail("invalid-seed-task", "hub.tasks.seed")
            continue
        task = row["id"]
        needs = row.get("needs", [])
        if (task in tasks or row.get("owner") not in (*seats, None) or not isinstance(needs, list)
                or len(needs) > MAX_TASKS or not all(_valid_id(need) for need in needs)
                or len(set(needs)) != len(needs)):
            lint.fail("invalid-seed-task", task)
            continue
        tasks[task] = tuple(needs)
    pending = set(tasks)
    for _ in range(len(tasks)):
        ready = {task for task in pending if not set(tasks[task]) & pending}
        if not ready:
            break
        pending -= ready
    for task, needs in tasks.items():
        if set(needs) - tasks.keys():
            lint.fail("orphan-dependency", task)
        if task in pending:
            lint.fail("cyclic-dependency", task)
    return tasks


def _mentions(text: str, term: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", text, re.I) is not None


def _producers(prompts: Mapping[str, str]) -> dict[str, set[str]]:
    producers: dict[str, set[str]] = {}
    for seat, prompt in prompts.items():
        for match in DONE_RE.finditer(prompt):
            task = match[1] or match[2]
            producers.setdefault(task, set()).add(seat)
    return producers


def _check_graph(
    lint: Lint, schemas: Mapping[str, set[str]], seed: Mapping[str, tuple[str, ...]],
    producers: Mapping[str, set[str]], prompts: Mapping[str, str],
) -> None:
    known = set(producers) | set(seed)
    waits: dict[str, set[str]] = {}
    for seat, prompt in prompts.items():
        waits[seat] = {match[1] or match[2] for match in WAIT_RE.finditer(prompt)}
        if waits[seat] - known:
            lint.fail("orphan-dependency", seat)
    for task, fields in schemas.items():
        owners = producers.get(task, set())
        if not owners:
            lint.fail("orphan-schema", task)
            continue
        if len(owners) != 1:
            lint.fail("ambiguous-producer", task)
            continue
        owner = next(iter(owners))
        prompt = prompts[owner]
        for field in sorted(fields):
            if not _mentions(prompt, field):
                lint.fail("missing-field", f"{task}/{field}")
        peer = any(_mentions(text, task) for seat, text in prompts.items() if seat != owner)
        dependency = any(other != task and producers.get(other, set()) - {owner}
                         for other in waits[owner])
        if not peer and not dependency and not seed.get(task):
            lint.fail("orphan-handoff", task)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(pairs) > MAX_FIELDS or len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("invalid JSON object members")
    return dict(pairs)


def _object(lint: Lint, raw: str, location: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        lint.fail("invalid-result-example", location)
        return None
    if not isinstance(value, dict) or len(value) > MAX_FIELDS:
        lint.fail("invalid-result-example", location)
        return None
    if any(not isinstance(value_, str) or not value_.strip() for value_ in value.values()):
        lint.fail("invalid-result-field", location)
    return value


def _compare_fields(lint: Lint, required: set[str], actual: set[str], location: str) -> None:
    if required - actual:
        lint.fail("missing-field", location)
    if actual - required:
        lint.fail("missing-schema-field", location)


def _check_examples(
    lint: Lint, schemas: Mapping[str, set[str]], prompts: Mapping[str, str], wire: Mapping[str, Any],
    producers: Mapping[str, set[str]],
) -> None:
    for seat, prompt in prompts.items():
        for match in RESULT_RE.finditer(prompt):
            task = match[1]
            location = f"{seat}/{task}/result"
            value = _object(lint, match[2], location)
            if value is not None:
                _compare_fields(lint, schemas.get(task, set()), set(value), location)
                _check_digest_example(lint, value, location)
                _check_wire_example(lint, value, wire, location)
        for match in NOTE_RE.finditer(prompt):
            location = f"{seat}/contract-note"
            value = _object(lint, match[2], location)
            if value is None:
                continue
            task = value.get("task")
            target = match[1]
            if (not isinstance(task, str) or task not in schemas or target not in prompts
                    or target == seat or seat not in producers.get(task, set())
                    or not _mentions(prompts[target], task)):
                lint.fail("orphan-note", location)
                continue
            _compare_fields(lint, schemas[task], set(value) - {"task"}, location)
            _check_digest_example(lint, value, location)
            _check_wire_example(lint, value, wire, location)


def _check_digest_example(lint: Lint, value: Mapping[str, Any], location: str) -> None:
    for field, member in value.items():
        if (field.endswith(("sha256", "checksum", "digest")) and isinstance(member, str)
                and DIGEST_RE.fullmatch(member)):
            lint.fail("answer-leak", location)


def _check_wire_example(lint: Lint, value: Mapping[str, Any], wire: Mapping[str, Any], location: str) -> None:
    if any(field in value and value[field] != expected for field, expected in wire.items()):
        lint.fail("wire-mismatch", location)


def _check_prose(lint: Lint, schemas: Mapping[str, set[str]], prompts: Mapping[str, str]) -> None:
    for seat, prompt in prompts.items():
        for match in DONE_RE.finditer(prompt):
            if match[1] is not None:
                continue
            task = match[2]
            excerpt = prompt[match.end():match.end() + 500].split("\n", 1)[0]
            listed = set(ASSIGN_RE.findall(excerpt))
            for fields in FIELDS_RE.findall(excerpt):
                listed.update(re.findall(r"`([a-z_]+)`", fields))
            if listed - schemas.get(task, set()):
                lint.fail("missing-schema-field", f"{seat}/{task}/prose")


def _private_digests(content: spec.TaskContent) -> set[str]:
    digests = {sha256_text(text) for files in content.gold_files.values() for path, text in files.items()
               if text != content.seed_files.get(path)}
    digests.update(value.lower() for key, value in content.expect.items()
                   if key.endswith(("sha256", "checksum", "digest")) and isinstance(value, str)
                   and DIGEST_RE.fullmatch(value))
    return digests


def _check_leaks(lint: Lint, content: spec.TaskContent) -> None:
    digests = _private_digests(content)
    private_sources = {text.strip() for files in content.gold_files.values() for path, text in files.items()
                       if text != content.seed_files.get(path) and len(text.strip()) >= 80}
    private_sources.update(text.strip() for text in content.hidden_files.values() if len(text.strip()) >= 80)
    for seat, prompt in content.instructions.items():
        location = f"instructions/{seat}"
        if any(source in prompt for source in private_sources):
            lint.fail("answer-leak", location)
        if any(match[0].lower() in digests for match in DIGEST_RE.finditer(prompt)):
            lint.fail("answer-leak", location)
        for key in ("module", "function"):
            value = content.expect.get(key)
            if isinstance(value, str) and value and _mentions(prompt, value):
                lint.fail("answer-leak", location)
    for path, text in content.seed_files.items():
        if text.strip() in private_sources or any(match[0].lower() in digests for match in DIGEST_RE.finditer(text)):
            lint.fail("answer-leak", f"seed/{path}")


def _bounded(content: spec.TaskContent) -> bool:
    files = (content.seed_files, content.hidden_files, *content.gold_files.values())
    return (2 <= len(content.seats) <= 8 and len(content.instructions) <= 8
            and len(content.gold_files) <= 8 and len(content.expect) <= MAX_FIELDS
            and all(len(prompt) <= spec.MAX_FILE_CHARS for prompt in content.instructions.values())
            and all(len(table) <= spec.MAX_FILES for table in files)
            and all(len(text) <= spec.MAX_FILE_CHARS for table in files for text in table.values()))


def _lint_content(lint: Lint, content: spec.TaskContent) -> int:
    if not _bounded(content):
        lint.fail("content-bound", "suite")
        return 0
    config = content.hub.get("tasks", {})
    if not isinstance(config, Mapping):
        lint.fail("invalid-task-config", "hub.tasks")
        return 0
    schemas = _schemas(lint, config.get("schemas", {}))
    seed = _seed_tasks(lint, config.get("seed", []), content.seats)
    prompts = content.instructions
    producers = _producers(prompts)
    _check_graph(lint, schemas, seed, producers, prompts)
    wire = content.expect.get("wire", {})
    if not isinstance(wire, Mapping) or len(wire) > MAX_FIELDS:
        lint.fail("invalid-wire", "expect.wire")
        wire = {}
    if wire and not any(set(wire) | {"sha256"} <= fields for fields in schemas.values()):
        lint.fail("missing-schema-field", "expect.wire")
    _check_examples(lint, schemas, prompts, wire, producers)
    _check_prose(lint, schemas, prompts)
    _check_leaks(lint, content)
    return len(schemas)


def lint_all(task: str | None = None, *, contents: Sequence[spec.TaskContent] | None = None) -> Report:
    source = builder.all_contents() if contents is None else contents
    assert 0 < len(source) <= MAX_SUITES
    selected = sorted((content for content in source if task is None or content.name == task), key=lambda c: c.name)
    if not selected:
        raise ValueError(f"unknown suite: {task}")
    findings: list[Finding] = []
    handoffs = 0
    for content in selected:
        lint = Lint(content.name)
        handoffs += _lint_content(lint, content)
        findings.extend(lint.findings)
    findings.sort(key=lambda row: (row["task"], row["code"], row["location"]))
    return {"schema": SCHEMA, "ok": not findings, "suites_checked": len(selected),
            "handoffs_checked": handoffs, "findings_count": len(findings), "findings": findings}


def format_text(report: Report) -> str:
    lines = ["Repo suites handoff lint"]
    lines.extend(f"FAIL {row['task']} {row['code']} {row['location']}" for row in report["findings"])
    lines.append(f"ok={report['ok']} suites_checked={report['suites_checked']} "
                 f"handoffs_checked={report['handoffs_checked']} findings_count={report['findings_count']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = lint_all(args.task)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _fault(content: spec.TaskContent, code: str) -> Report:
    report = lint_all(contents=(content,))
    assert not report["ok"] and any(row["code"] == code for row in report["findings"]), report
    assert report == lint_all(contents=(content,))
    return report


def _dst_prompt_faults(content: spec.TaskContent) -> None:
    seat = next(seat for seat, text in content.instructions.items() if RESULT_RE.search(text))
    prompt = content.instructions[seat]
    match = RESULT_RE.search(prompt)
    assert match is not None
    members = json.loads(match[2])
    assert "sha256" in members
    del members["sha256"]
    missing = prompt[:match.start(2)] + canon(members) + prompt[match.end(2):]
    _fault(replace(content, instructions={**content.instructions, seat: missing}), "missing-field")
    waiting = prompt + "\nWait for `absent-task` before pushing.\n"
    _fault(replace(content, instructions={**content.instructions, seat: waiting}), "orphan-dependency")
    note = NOTE_RE.search(prompt)
    assert note is not None
    bad_note = prompt[:note.start(1)] + "absent-seat" + prompt[note.end(1):]
    _fault(replace(content, instructions={**content.instructions, seat: bad_note}), "orphan-note")


def _dst_faults(content: spec.TaskContent) -> spec.TaskContent:
    config = content.hub["tasks"]
    schemas = config["schemas"]
    task = next(task for task, fields in schemas.items() if len(fields) > 1)
    missing = {**schemas, task: schemas[task][:-1]}
    _fault(replace(content, hub={**content.hub, "tasks": {**config, "schemas": missing}}), "missing-schema-field")
    orphan = {**schemas, "absent-task": ["sha256"]}
    _fault(replace(content, hub={**content.hub, "tasks": {**config, "schemas": orphan}}), "orphan-schema")
    seed = [{"id": "broken-task", "owner": content.seats[0], "needs": ["missing-task"]}]
    _fault(replace(content, hub={**content.hub, "tasks": {**config, "seed": seed}}), "orphan-dependency")
    _dst_prompt_faults(content)
    seat = next(seat for seat, text in content.instructions.items() if "<digest>" in text)
    digest = sha256_text(next(iter(content.gold_files[seat].values())))
    prompts = {**content.instructions, seat: content.instructions[seat].replace("<digest>", digest)}
    leaked = replace(content, instructions=prompts)
    report = _fault(leaked, "answer-leak")
    assert digest not in canon(report)
    return leaked


def _dst_cli(root: Path, content: spec.TaskContent, fault: spec.TaskContent) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and not errors and all(flag in output for flag in ("--json", "--strict", "--out", "--task"))
    code, output, errors = _capture(("--task", "not-a-suite"))
    assert code == 2 and not output and "unknown suite" in errors
    args = ("--task", content.name, "--json")
    target = root / "nested" / "handoff.json"
    code, output, errors = _capture((*args, "--strict", "--out", str(target)))
    assert code == 0 and not errors and json.loads(output)["ok"]
    assert output == target.read_text(encoding="utf-8") == canon(json.loads(output)) + "\n"
    assert _capture(args) == (0, output, "")
    code, output, errors = _capture(("--task", content.name))
    assert code == 0 and not errors and "Repo suites handoff lint" in output
    with patch.object(builder, "all_contents", return_value=(fault,)):
        code, output, errors = _capture((*args, "--strict"))
        assert code == 1 and not errors and not json.loads(output)["ok"]
        assert _capture(args) == (0, output, "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    report = lint_all(contents=contents)
    assert report["ok"], report
    assert report["suites_checked"] == len(contents) and report["handoffs_checked"] > 0
    content = next(content for content in contents if content.expect.get("wire"))
    fault = _dst_faults(content)
    with tempfile.TemporaryDirectory(prefix="handoff-lint-", dir=root) as raw:
        _dst_cli(Path(raw), content, fault)


if __name__ == "__main__":
    raise SystemExit(main())
