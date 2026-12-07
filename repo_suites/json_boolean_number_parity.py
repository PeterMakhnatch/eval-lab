from __future__ import annotations

import argparse
import io
import json
import math
import random
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_JSON_BYTES = 1 << 20
MAX_NODES = 1 << 20
MAX_DEPTH = 256
MAX_PATH_CHARS = 4096
MAX_DETAIL_CHARS = 200
DEFAULT_MAX_FIELDS = 256
MAX_FIELDS_LIMIT = 4096
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_TIMEOUT_SECONDS = 600.0
PLACEHOLDER = "{json}"
OUTCOMES = ("pass", "fail", "error")
SIMPLE_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
TOKEN_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|true|false', re.DOTALL)

type Outcome = tuple[str, str]
type Runner = Callable[[bytes], Outcome]


class _Object:
    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        self.pairs = pairs


def _ignore_number(_: str) -> None:
    return None


def _reject_constant(token: str) -> None:
    raise ValueError(f"invalid JSON numeric constant: {token}")


_DECODER = json.JSONDecoder(
    object_pairs_hook=_Object,
    parse_int=_ignore_number,
    parse_float=_ignore_number,
    parse_constant=_reject_constant,
)


def _load_sample(path: Path) -> str:
    if not path.is_file():
        raise ValueError(f"not a regular JSON file: {path}")
    with path.open("rb") as source:
        data = source.read(MAX_JSON_BYTES + 1)
    if len(data) > MAX_JSON_BYTES:
        raise ValueError(f"sample exceeds {MAX_JSON_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"sample is not UTF-8: {exc.reason}") from exc


def _child_path(path: str, segment: str | int) -> str:
    if isinstance(segment, int):
        child = f"{path}[{segment}]"
    elif SIMPLE_KEY_RE.fullmatch(segment):
        child = f"{path}.{segment}"
    else:
        child = f"{path}[{json.dumps(segment, ensure_ascii=True)}]"
    if len(child) > MAX_PATH_CHARS:
        raise ValueError(f"JSONPath exceeds {MAX_PATH_CHARS} characters")
    return child


def _boolean_paths(root: Any) -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    stack: list[tuple[Any, str, int]] = [(root, "$", 0)]
    nodes = 0
    while stack:
        value, path, depth = stack.pop()
        nodes += 1
        if nodes > MAX_NODES:
            raise ValueError(f"sample exceeds {MAX_NODES} JSON values")
        if depth > MAX_DEPTH:
            raise ValueError(f"JSON nesting exceeds {MAX_DEPTH} levels")
        if isinstance(value, bool):
            found.append((path, value))
        elif isinstance(value, _Object):
            for key, child in reversed(value.pairs):
                stack.append((child, _child_path(path, key), depth + 1))
        elif isinstance(value, list):
            for index in range(len(value) - 1, -1, -1):
                stack.append((value[index], _child_path(path, index), depth + 1))
    return found


def _literal_offsets(text: str, limit: int) -> list[tuple[int, bool]]:
    found: list[tuple[int, bool]] = []
    for match in TOKEN_RE.finditer(text):
        token = match.group()
        if token[0] == '"':
            continue
        if len(found) == limit:
            raise ValueError(f"sample has more than {limit} boolean fields; raise --max-fields")
        found.append((match.start(), token == "true"))
    return found


def boolean_fields(text: str, max_fields: int) -> list[dict[str, Any]]:
    assert 0 < max_fields <= MAX_FIELDS_LIMIT
    try:
        root = _DECODER.decode(text)
    except RecursionError as exc:
        raise ValueError(f"JSON nesting exceeds {MAX_DEPTH} levels") from exc
    paths = _boolean_paths(root)
    if len(paths) > max_fields:
        raise ValueError(f"sample has {len(paths)} boolean fields; raise --max-fields")
    offsets = _literal_offsets(text, max_fields)
    assert len(paths) == len(offsets)
    fields = []
    for (path, value), (offset, literal) in zip(paths, offsets, strict=True):
        assert value is literal
        fields.append({"path": path, "offset": offset, "original": value, "replacement": int(value)})
    if not fields:
        raise ValueError("sample has no boolean fields to probe")
    return fields


def _mutate(text: str, field: Mapping[str, Any]) -> str:
    offset = field["offset"]
    literal = "true" if field["original"] else "false"
    assert text.startswith(literal, offset)
    return text[:offset] + str(field["replacement"]) + text[offset + len(literal):]


def _checked(outcome: Outcome) -> Outcome:
    status, detail = outcome
    assert status in OUTCOMES, status
    assert isinstance(detail, str)
    return status, detail[:MAX_DETAIL_CHARS]


def probe(text: str, runner: Runner, max_fields: int = DEFAULT_MAX_FIELDS) -> dict[str, Any]:
    fields = boolean_fields(text, max_fields)
    baseline, baseline_detail = _checked(runner(text.encode("utf-8")))
    probes: list[dict[str, Any]] = []
    if baseline == "pass":
        for field in fields:
            status, detail = _checked(runner(_mutate(text, field).encode("utf-8")))
            probes.append({**field, "outcome": status, "detail": detail})
    parity = [row["path"] for row in probes if row["outcome"] == "pass"]
    errors = sum(row["outcome"] == "error" for row in probes)
    measured = baseline == "pass" and errors == 0
    assert len(probes) in (0, len(fields))
    return {
        "schema": SCHEMA,
        "ok": measured and not parity,
        "measured": measured,
        "baseline": baseline,
        "baseline_detail": baseline_detail,
        "boolean_fields": len(fields),
        "parity_count": len(parity),
        "error_count": errors,
        "parity_fields": parity,
        "probes": probes,
    }


def subprocess_runner(argv: Sequence[str], timeout: float, workdir: Path) -> Runner:
    assert argv and 0 < timeout <= MAX_TIMEOUT_SECONDS
    assert workdir.is_dir()
    uses_file = any(PLACEHOLDER in arg for arg in argv)
    target = workdir / "document.json"

    def run(data: bytes) -> Outcome:
        command = list(argv)
        if uses_file:
            target.write_bytes(data)
            command = [arg.replace(PLACEHOLDER, str(target)) for arg in argv]
        try:
            completed = subprocess.run(
                command,
                input=b"" if uses_file else data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "error", f"timeout after {timeout:g}s"
        except OSError as exc:
            return "error", f"cannot run verifier: {exc.strerror or exc}"
        if completed.returncode < 0:
            return "error", f"killed by signal {-completed.returncode}"
        if completed.returncode == 0:
            return "pass", ""
        return "fail", f"exit {completed.returncode}"

    return run


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number of seconds") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(f"must be in (0, {MAX_TIMEOUT_SECONDS:g}] seconds")
    return value


def _max_fields(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not 0 < value <= MAX_FIELDS_LIMIT:
        raise argparse.ArgumentTypeError(f"must be in [1, {MAX_FIELDS_LIMIT}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.json_boolean_number_parity",
        description=(
            "Run a typed JSON verifier on a valid sample, then on one copy per boolean field "
            "with true replaced by 1 or false by 0, and report copies that still pass."
        ),
    )
    parser.add_argument("sample", type=Path, help="valid JSON document the verifier accepts")
    parser.add_argument(
        "--verifier", required=True,
        help=f"verifier command; exit 0 means pass; {PLACEHOLDER} names the document file, else stdin",
    )
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT_SECONDS, help="seconds per run")
    parser.add_argument("--max-fields", type=_max_fields, default=DEFAULT_MAX_FIELDS)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on parity or unmeasured probes")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _verifier_argv(raw: str) -> list[str]:
    try:
        argv = shlex.split(raw)
    except ValueError as exc:
        raise ValueError(f"cannot parse --verifier: {exc}") from exc
    if not argv:
        raise ValueError("--verifier must name a command")
    return argv


def _text_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"baseline={report['baseline']} measured={str(report['measured']).lower()} "
        f"boolean_fields={report['boolean_fields']} parity_count={report['parity_count']} "
        f"error_count={report['error_count']}"
    ]
    if report["baseline_detail"]:
        lines.append(f"baseline_detail={json.dumps(report['baseline_detail'])}")
    for row in report["probes"]:
        if row["outcome"] == "fail":
            continue
        original = "true" if row["original"] else "false"
        label = "parity" if row["outcome"] == "pass" else "error"
        suffix = f" {json.dumps(row['detail'])}" if row["detail"] else ""
        lines.append(f"{label} {row['path']}: {original} -> {row['replacement']}{suffix}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None and args.out.exists() and args.sample.samefile(args.out):
            raise ValueError("--out must not overwrite the sample JSON")
        command = _verifier_argv(args.verifier)
        text = _load_sample(args.sample)
        with TemporaryDirectory(prefix="rs-bool-parity-") as workdir:
            runner = subprocess_runner(command, args.timeout, Path(workdir))
            report = probe(text, runner, args.max_fields)
        rendered = canon(report) if args.json else _text_report(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


DST_DOCUMENT = (
    '{"config": {"enabled": true, "flags": [false, true]}, '
    r'"meta": {"note": "true \"false\" \\", "ratio": 1.10, "odd key": [null, true]}, '
    '"deep": {"a": {"b": {"c": false}}}}'
)
DST_NOTE = 'true "false" \\'
DST_FIELDS: dict[str, tuple[str | int, ...]] = {
    "$.config.enabled": ("config", "enabled"),
    "$.config.flags[0]": ("config", "flags", 0),
    "$.config.flags[1]": ("config", "flags", 1),
    '$.meta["odd key"][1]': ("meta", "odd key", 1),
    "$.deep.a.b.c": ("deep", "a", "b", "c"),
}
DST_LOOSE = {"$.config.enabled": "isinstance", "$.deep.a.b.c": "membership"}
DST_SCRIPT = """import json, sys
doc = json.load(open(sys.argv[1])) if len(sys.argv) > 1 else json.load(sys.stdin)
values = [doc["config"]["flags"][0], doc["config"]["flags"][1], doc["deep"]["a"]["b"]["c"]]
ok = all(type(v) is bool for v in values) and isinstance(doc["config"]["enabled"], int)
raise SystemExit(0 if ok else 3)
"""


def _dst_accepts(value: Any, rule: str) -> bool:
    if rule == "isinstance":
        return isinstance(value, int)
    if rule == "membership":
        return value in (True, False)
    assert rule == "typed"
    return type(value) is bool


def _dst_verifier(loose: Mapping[str, str], calls: list[bytes]) -> Runner:
    def run(data: bytes) -> Outcome:
        assert len(calls) < 64
        calls.append(data)
        assert b'"ratio": 1.10' in data
        doc = json.loads(data)
        if doc["meta"]["note"] != DST_NOTE:
            return "fail", "note changed"
        for path, keys in DST_FIELDS.items():
            value: Any = doc
            for key in keys:
                value = value[key]
            if not _dst_accepts(value, loose.get(path, "typed")):
                return "fail", f"{path} is not a boolean"
        return "pass", ""

    return run


def _dst_faulty(inner: Runner, seed: int, injected: list[int]) -> Runner:
    rng = random.Random(seed)
    calls = [0]

    def run(data: bytes) -> Outcome:
        calls[0] += 1
        if rng.random() < 0.3:
            injected.append(calls[0])
            return "error", "injected timeout " + "x" * (MAX_DETAIL_CHARS * 2)
        return inner(data)

    return run


def _dst_happy() -> None:
    fields = boolean_fields(DST_DOCUMENT, DEFAULT_MAX_FIELDS)
    assert [row["path"] for row in fields] == list(DST_FIELDS)
    strict_calls: list[bytes] = []
    clean = probe(DST_DOCUMENT, _dst_verifier({}, strict_calls))
    assert clean["ok"] and clean["measured"] and clean["parity_fields"] == []
    assert clean["boolean_fields"] == len(DST_FIELDS) == len(strict_calls) - 1
    assert strict_calls[0] == DST_DOCUMENT.encode("utf-8")
    for data, row in zip(strict_calls[1:], clean["probes"], strict=True):
        assert row["outcome"] == "fail" and len(data) == len(DST_DOCUMENT) - 3 - (not row["original"])
    loose_calls: list[bytes] = []
    loose = probe(DST_DOCUMENT, _dst_verifier(DST_LOOSE, loose_calls))
    assert not loose["ok"] and loose["measured"] and loose["error_count"] == 0
    assert loose["parity_fields"] == list(DST_LOOSE)
    assert loose == probe(DST_DOCUMENT, _dst_verifier(DST_LOOSE, []))
    duplicate = boolean_fields('{"a": true, "a": false, "b": "false"}', 2)
    assert [(row["path"], row["offset"], row["replacement"]) for row in duplicate] == [
        ("$.a", 6, 1), ("$.a", 17, 0)
    ]
    for invalid in ('{"a": 1}', '{"a": NaN, "b": true}', '{"a": true', "[" * 300 + "true" + "]" * 300):
        try:
            boolean_fields(invalid, DEFAULT_MAX_FIELDS)
        except ValueError:
            continue
        raise AssertionError(invalid)
    try:
        boolean_fields(DST_DOCUMENT, len(DST_FIELDS) - 1)
    except ValueError as exc:
        assert "--max-fields" in str(exc)
    else:
        raise AssertionError("max fields must bound the probe")


def _dst_faults() -> None:
    for seed in range(32):
        injected: list[int] = []
        report = probe(DST_DOCUMENT, _dst_faulty(_dst_verifier(DST_LOOSE, []), seed, injected))
        assert report == probe(DST_DOCUMENT, _dst_faulty(_dst_verifier(DST_LOOSE, []), seed, []))
        assert report["ok"] is False or not injected
        if injected and injected[0] == 1:
            assert report["baseline"] == "error" and report["probes"] == []
            assert not report["measured"] and len(report["baseline_detail"]) == MAX_DETAIL_CHARS
            continue
        errors = [row["path"] for row in report["probes"] if row["outcome"] == "error"]
        assert report["error_count"] == len(injected) == len(errors)
        assert report["measured"] is (not injected)
        assert set(report["parity_fields"]) | set(errors) >= set(DST_LOOSE)
        assert set(report["parity_fields"]) <= set(DST_LOOSE)


def _dst_subprocess_faults(root: Path) -> None:
    results = [
        subprocess.TimeoutExpired("verifier", 1.5),
        FileNotFoundError(2, "No such file or directory"),
        subprocess.CompletedProcess(("verifier",), -9),
        subprocess.CompletedProcess(("verifier",), 0),
        subprocess.CompletedProcess(("verifier",), 7),
    ]
    with patch.object(subprocess, "run", side_effect=results) as fake:
        runner = subprocess_runner(("verifier", "--doc", PLACEHOLDER), 1.5, root)
        outcomes = [runner(b"{}") for _ in results]
    assert outcomes == [
        ("error", "timeout after 1.5s"),
        ("error", "cannot run verifier: No such file or directory"),
        ("error", "killed by signal 9"),
        ("pass", ""),
        ("fail", "exit 7"),
    ]
    assert fake.call_args.args[0] == ["verifier", "--doc", str(root / "document.json")]
    assert (root / "document.json").read_bytes() == b"{}"


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(root: Path) -> None:
    sample = root / "sample.json"
    sample.write_text(DST_DOCUMENT, encoding="utf-8")
    script = root / "verifier.py"
    script.write_text(DST_SCRIPT, encoding="utf-8")
    python = shlex.join((sys.executable, "-I", "-S", str(script)))
    code, help_text, errors = _dst_capture(("--help",))
    assert code == 0 and "--verifier" in help_text and "--max-fields" in help_text and errors == ""
    target = root / "nested" / "report.json"
    argv = (str(sample), "--verifier", f"{python} {PLACEHOLDER}", "--json", "--strict")
    code, output, errors = _dst_capture((*argv, "--out", str(target)))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert target.read_text(encoding="utf-8") == output
    assert report["measured"] and report["parity_fields"] == ["$.config.enabled", '$.meta["odd key"][1]']
    assert [row["outcome"] for row in report["probes"]] == ["pass", "fail", "fail", "pass", "fail"]
    code, stdin_output, errors = _dst_capture((str(sample), "--verifier", python, "--json"))
    assert code == 0 and errors == "" and stdin_output == output
    code, text, errors = _dst_capture((str(sample), "--verifier", python, "--max-fields", "5"))
    assert code == 0 and errors == "" and "parity $.config.enabled: true -> 1" in text
    reject = shlex.join((sys.executable, "-I", "-S", "-c", "raise SystemExit(4)"))
    code, output, errors = _dst_capture((str(sample), "--verifier", reject, "--json", "--strict"))
    assert code == 1 and errors == "" and json.loads(output)["baseline_detail"] == "exit 4"
    assert json.loads(output)["probes"] == [] and not json.loads(output)["measured"]
    _dst_usage_errors(root, sample, python)


def _dst_usage_errors(root: Path, sample: Path, python: str) -> None:
    empty = root / "empty.json"
    empty.write_text('{"count": 1}', encoding="utf-8")
    original = sample.read_bytes()
    cases: list[tuple[str, ...]] = [
        (str(sample),),
        (str(sample), "--verifier", ""),
        (str(sample), "--verifier", "'unterminated"),
        (str(sample), "--verifier", python, "--out", str(sample)),
        (str(sample), "--verifier", python, "--max-fields", "4"),
        (str(empty), "--verifier", python),
        (str(root / "missing.json"), "--verifier", python),
    ]
    cases.extend((str(sample), "--verifier", python, "--timeout", v) for v in ("0", "-1", "nan", "inf", "601"))
    cases.extend((str(sample), "--verifier", python, "--max-fields", v) for v in ("0", "4097", "x"))
    for case in cases:
        code, output, errors = _dst_capture(case)
        assert code == 2 and output == "" and "error:" in errors, case
    assert sample.read_bytes() == original


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_happy()
    _dst_faults()
    with TemporaryDirectory(prefix="rs-bool-parity-dst-", dir=root) as raw:
        workdir = Path(raw)
        _dst_subprocess_faults(workdir)
        _dst_cli(workdir)
    args = build_parser().parse_args(("sample.json", "--verifier", "true"))
    assert args.timeout == DEFAULT_TIMEOUT_SECONDS and args.max_fields == DEFAULT_MAX_FIELDS
    assert args.out is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
