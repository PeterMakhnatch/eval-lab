from __future__ import annotations

import argparse
import io
import json
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_RECORDS = 64
MAX_INPUT_BYTES = 1 << 20
CASE_NAMES = ("valid", "changed_first", "missing_last", "extra_record")
EXPECTED_ACCEPT = {
    "valid": True,
    "changed_first": False,
    "missing_last": False,
    "extra_record": False,
}
COMPARISONS = ("exact", "prefix-only")
DEFAULT_RECORDS = (
    {"seq": 1, "kind": "create", "path": "alpha.txt"},
    {"seq": 2, "kind": "append", "path": "alpha.txt", "data": "one"},
    {"seq": 3, "kind": "commit", "digest": "abc123"},
)
Comparator = Callable[[Sequence[Any], Sequence[Any]], bool]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_record_count",
        description="Probe exact-record verification with content and record-count mutations.",
        epilog="The valid result must pass. A changed first record, a missing last record, and "
        "an extra record must fail. The prefix-only reference exposes comparisons that omit "
        "length checks. Exit codes: 0 report written, 1 failed probe with --strict, 2 input error.",
    )
    parser.add_argument("--records", type=Path, help="JSON array of expected records; default: built-in records")
    parser.add_argument("--comparison", choices=COMPARISONS, default="exact")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when exact-record semantics fail")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def exact_records(expected: Sequence[Any], actual: Sequence[Any]) -> bool:
    assert len(expected) <= MAX_RECORDS and len(actual) <= MAX_RECORDS + 1
    if len(expected) != len(actual):
        return False
    return all(left == right for left, right in zip(expected, actual, strict=True))


def prefix_only_records(expected: Sequence[Any], actual: Sequence[Any]) -> bool:
    assert len(expected) <= MAX_RECORDS and len(actual) <= MAX_RECORDS + 1
    return all(left == right for left, right in zip(expected, actual, strict=False))


def _normalize_records(records: Sequence[Any]) -> list[Any]:
    if isinstance(records, (str, bytes, bytearray)) or not 1 <= len(records) <= MAX_RECORDS:
        raise ValueError(f"records must contain between 1 and {MAX_RECORDS} items")
    normalized = json.loads(canon(list(records)))
    assert isinstance(normalized, list) and len(normalized) == len(records)
    return normalized


def _load_records(path: Path | None) -> list[Any]:
    if path is None:
        return _normalize_records(DEFAULT_RECORDS)
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError(f"record input exceeds {MAX_INPUT_BYTES} bytes")
    value = json.loads(raw)
    if not isinstance(value, list):
        raise ValueError("record input must be a JSON array")
    return _normalize_records(value)


def _mutations(records: Sequence[Any]) -> dict[str, list[Any]]:
    valid = _normalize_records(records)
    changed = _normalize_records(valid)
    changed[0] = {"record_count_probe": "changed_first", "original": changed[0]}
    missing = _normalize_records(valid)
    missing.pop()
    extra = _normalize_records(valid)
    extra.append({"record_count_probe": "extra_record"})
    cases = {"valid": valid, "changed_first": changed, "missing_last": missing, "extra_record": extra}
    assert tuple(cases) == CASE_NAMES
    assert changed[0] != valid[0] and len(missing) == len(valid) - 1
    assert len(extra) == len(valid) + 1
    return cases


def _observe(compare: Comparator, expected: Sequence[Any], actual: Sequence[Any]) -> tuple[bool | None, str | None]:
    try:
        accepted = compare(expected, actual)
    except OSError as exc:
        return None, str(exc)
    if type(accepted) is not bool:
        raise ValueError("comparator must return a boolean")
    return accepted, None


def _probe(records: Sequence[Any], compare: Comparator) -> list[dict[str, Any]]:
    rows = []
    for name, actual in _mutations(records).items():
        accepted, error = _observe(compare, records, actual)
        expected_accept = EXPECTED_ACCEPT[name]
        rows.append({
            "case": name,
            "expected_records": len(records),
            "actual_records": len(actual),
            "expected_accept": expected_accept,
            "accepted": accepted,
            "error": error,
            "ok": accepted is not None and accepted == expected_accept,
        })
    assert len(rows) == len(CASE_NAMES)
    return rows


def _prefix_summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    accepted = {row["case"]: row["accepted"] for row in rows}
    exposed = accepted == {
        "valid": True,
        "changed_first": False,
        "missing_last": True,
        "extra_record": True,
    }
    return {
        "accepted_cases": [name for name in CASE_NAMES if accepted[name] is True],
        "rejected_cases": [name for name in CASE_NAMES if accepted[name] is False],
        "unmeasured_cases": [name for name in CASE_NAMES if accepted[name] is None],
        "prefix_only_comparison_exposed": exposed,
    }


def build_report(
    records: Sequence[Any], comparison: str = "exact", *, comparator: Comparator | None = None
) -> dict[str, Any]:
    if comparison not in COMPARISONS:
        raise ValueError(f"unknown comparison: {comparison}")
    normalized = _normalize_records(records)
    selected = comparator or (exact_records if comparison == "exact" else prefix_only_records)
    rows = _probe(normalized, selected)
    prefix_rows = _probe(normalized, prefix_only_records) if comparison == "exact" else rows
    report = {
        "schema": SCHEMA,
        "comparison": comparison,
        "record_count": len(normalized),
        "cases": rows,
        "prefix_only_reference": _prefix_summary(prefix_rows),
        "ok": all(row["ok"] for row in rows),
    }
    assert report["prefix_only_reference"]["prefix_only_comparison_exposed"] or comparison == "prefix-only"
    return report


def format_text(report: dict[str, Any]) -> str:
    reference = report["prefix_only_reference"]
    lines = [
        "Repo suites verifier record count",
        f"comparison={report['comparison']} records={report['record_count']} ok={report['ok']}",
    ]
    for row in report["cases"]:
        status = "PASS" if row["ok"] else "UNMEASURED" if row["accepted"] is None else "FAIL"
        lines.append(
            f"{status} {row['case']} accepted={row['accepted']} expected_accept={row['expected_accept']} "
            f"records={row['actual_records']}/{row['expected_records']}"
        )
        if row["error"] is not None:
            lines.append(f"  error={row['error']}")
    lines.append(f"prefix_only_accepts={','.join(reference['accepted_cases']) or 'none'}")
    lines.append(f"prefix_only_comparison_exposed={reference['prefix_only_comparison_exposed']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(_load_records(args.records), args.comparison)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_happy() -> None:
    exact = build_report(DEFAULT_RECORDS)
    assert exact["ok"] and exact["record_count"] == 3
    assert [row["accepted"] for row in exact["cases"]] == [True, False, False, False]
    assert all(row["ok"] for row in exact["cases"])
    reference = exact["prefix_only_reference"]
    assert reference["accepted_cases"] == ["valid", "missing_last", "extra_record"]
    assert reference["rejected_cases"] == ["changed_first"] and not reference["unmeasured_cases"]
    assert reference["prefix_only_comparison_exposed"]
    prefix = build_report(DEFAULT_RECORDS, "prefix-only")
    assert not prefix["ok"] and [row["accepted"] for row in prefix["cases"]] == [True, False, True, True]
    assert [row["ok"] for row in prefix["cases"]] == [True, True, False, False]
    assert prefix["prefix_only_reference"] == reference
    assert canon(exact) == canon(build_report(DEFAULT_RECORDS))


def _dst_fault() -> None:
    calls = []

    def faulty(expected: Sequence[Any], actual: Sequence[Any]) -> bool:
        name = CASE_NAMES[len(calls)]
        calls.append(name)
        if name == "missing_last":
            raise OSError("injected verifier read failure")
        return exact_records(expected, actual)

    report = build_report(DEFAULT_RECORDS, comparator=faulty)
    assert calls == list(CASE_NAMES) and not report["ok"]
    assert [row["accepted"] for row in report["cases"]] == [True, False, None, False]
    missing = report["cases"][2]
    assert missing["error"] == "injected verifier read failure" and not missing["ok"]
    assert report["prefix_only_reference"]["prefix_only_comparison_exposed"]


def _dst_input_errors(root: Path) -> None:
    for records in ((), tuple(range(MAX_RECORDS + 1))):
        try:
            build_report(records)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid record count accepted")
    bad = root / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    code, output, errors = _capture(("--records", str(bad)))
    assert code == 2 and not output and "JSON array" in errors
    bad.write_text("[1,]", encoding="utf-8")
    code, output, errors = _capture(("--records", str(bad)))
    assert code == 2 and not output and "error:" in errors


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and not errors and "--comparison" in output and "--records" in output
    target = root / "nested" / "report.json"
    code, output, errors = _capture(("--json", "--strict", "--out", str(target)))
    report = json.loads(output)
    assert code == 0 and not errors and report["ok"]
    assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
    code, output, errors = _capture(("--comparison", "prefix-only", "--strict", "--json"))
    assert code == 1 and not errors and not json.loads(output)["ok"]
    code, output, errors = _capture(("--comparison", "prefix-only"))
    assert code == 0 and not errors and "FAIL missing_last" in output and "FAIL extra_record" in output
    custom = root / "records.json"
    custom.write_text('[{"id":1},{"id":2}]', encoding="utf-8")
    code, output, errors = _capture(("--records", str(custom), "--json"))
    assert code == 0 and not errors and json.loads(output)["record_count"] == 2
    code, output, errors = _capture(("--comparison", "invalid"))
    assert code == 2 and not output and "invalid choice" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_happy()
    _dst_fault()
    with tempfile.TemporaryDirectory(prefix="dst-verifier-record-count-", dir=root) as raw:
        workspace = Path(raw)
        _dst_input_errors(workspace)
        _dst_cli(workspace)
    args = build_parser().parse_args(())
    assert args.records is None and args.comparison == "exact" and args.out is None
    assert not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
