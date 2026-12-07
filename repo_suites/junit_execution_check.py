from __future__ import annotations

import argparse
import io
import json
import os
import random
import stat
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NotRequired, TypedDict
from xml.parsers import expat

from .rt_common import canon

MAX_REPORTS = 256
MAX_XML_BYTES = 64 << 20
CHUNK_BYTES = 64 << 10
MAX_DEPTH = 64
SUITE_TAGS = ("testsuite", "testsuites")


def _count_cases(path: Path) -> tuple[int, int]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("expected a regular XML file")
    if info.st_size > MAX_XML_BYTES:
        raise ValueError(f"XML report exceeds {MAX_XML_BYTES} bytes")
    separator = "\x1f"
    parser = expat.ParserCreate(namespace_separator=separator)
    stack: list[str] = []
    namespace = ""
    total = skipped = 0

    def reject_doctype(*args: object) -> None:
        raise ValueError("DTD is not allowed")

    def start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal namespace, total, skipped
        if len(stack) >= MAX_DEPTH:
            raise ValueError(f"XML nesting exceeds {MAX_DEPTH} elements")
        uri, _, tag = name.rpartition(separator)
        if not stack:
            if tag not in SUITE_TAGS:
                raise ValueError("expected a testsuite or testsuites root")
            namespace = uri
            stack.append(tag)
            return
        parent = stack[-1]
        role = ""
        if uri == namespace:
            if parent in SUITE_TAGS and tag in SUITE_TAGS:
                role = tag
            elif parent == "testsuite" and tag == "testcase":
                role = tag
                total += 1
            elif parent == "testcase" and tag == "skipped":
                stack[-1] = "skipped-case"
                skipped += 1
        stack.append(role)

    def end_element(name: str) -> None:
        stack.pop()

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    consumed = 0
    try:
        with path.open("rb") as stream:
            for _ in range(MAX_XML_BYTES // CHUNK_BYTES + 1):
                chunk = stream.read(CHUNK_BYTES)
                if not chunk:
                    break
                consumed += len(chunk)
                if consumed > MAX_XML_BYTES:
                    raise ValueError(f"XML report exceeds {MAX_XML_BYTES} bytes")
                parser.Parse(chunk, False)
            else:
                raise ValueError("XML read limit exceeded")
            parser.Parse(b"", True)
    except (expat.ExpatError, LookupError) as exc:
        raise ValueError(f"malformed XML: {exc}") from exc
    assert not stack and 0 <= skipped <= total
    return total, skipped


class _Report(TypedDict):
    path: str
    status: str
    cases: int | None
    skipped: int | None
    executed: int | None
    detail: NotRequired[str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.junit_execution_check",
        description=(
            "Check whether each JUnit XML report records at least one non-skipped "
            "test case. Failed and errored cases count as executed."
        ),
    )
    parser.add_argument("reports", type=Path, nargs="+", metavar="REPORT", help="JUnit XML file")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any report lacks execution evidence")
    parser.add_argument("--out", type=Path, help="write the result here instead of stdout")
    return parser


def _check(path: Path) -> _Report:
    try:
        cases, skipped = _count_cases(path)
    except (OSError, ValueError) as exc:
        return {"path": str(path), "status": "invalid", "cases": None, "skipped": None,
                "executed": None, "detail": str(exc)}
    assert 0 <= skipped <= cases
    executed = cases - skipped
    status = "executed" if executed else "all-skipped" if cases else "empty"
    return {"path": str(path), "status": status, "cases": cases, "skipped": skipped,
            "executed": executed}


def _text(row: _Report) -> str:
    counts = row.get("detail") or f"cases={row['cases']} skipped={row['skipped']} executed={row['executed']}"
    return f"{row['status']}: {row['path']}: {counts}"


def _check_destination(out: Path, reports: Sequence[Path]) -> None:
    assert 0 < len(reports) <= MAX_REPORTS
    destination = os.path.realpath(out)
    exists = out.exists()
    if exists and not out.is_file():
        raise ValueError("--out must name a regular file")
    for path in reports:
        if os.path.realpath(path) == destination or (exists and path.is_file() and out.samefile(path)):
            raise ValueError("--out must not overwrite an input report")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if len(args.reports) > MAX_REPORTS:
        parser.error(f"at most {MAX_REPORTS} reports may be checked at once")
    try:
        if args.out is not None:
            _check_destination(args.out, args.reports)
        rows = [_check(path) for path in args.reports]
        ok = all(row["status"] == "executed" for row in rows)
        if args.json:
            text = canon({"schema": 1, "ok": ok, "reports": rows})
        else:
            text = "\n".join(_text(row) for row in rows)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not ok)


def _invoke(args: list[str], expected_code: int) -> str:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert code == expected_code, (args, code, stderr.getvalue())
    assert bool(stderr.getvalue()) == (code == 2)
    return stdout.getvalue()


def _check_batch(paths: Sequence[Path], expected: Sequence[tuple], strict_code: int) -> None:
    assert 0 < len(paths) == len(expected) <= MAX_REPORTS
    args = ["--json", *(str(path) for path in paths)]
    text = _invoke([*args, "--strict"], strict_code)
    assert text == _invoke(args, 0)
    payload = json.loads(text)
    assert text == canon(payload) + "\n"
    assert payload["ok"] is (strict_code == 0)
    rows = payload["reports"]
    for path, row, counts in zip(paths, rows, expected, strict=True):
        assert row["path"] == str(path)
        assert (row["status"], row["cases"], row["skipped"], row["executed"]) == counts
        if row["status"] == "invalid":
            assert row["detail"]


def _fixtures(work: Path) -> tuple[Path, Path, Path, Path]:
    executed = work / "executed.xml"
    executed.write_text(
        '<testsuites tests="900" skipped="800">'
        '<testsuite name="outer" tests="700" skipped="600">'
        '<testcase name="duplicate"/>'
        '<testcase name="duplicate"><failure message="x"/></testcase>'
        '<testsuite name="inner" tests="500" skipped="400">'
        '<testcase name="duplicate"><error message="x"/></testcase>'
        '<testcase name="skipped"><skipped/></testcase>'
        '</testsuite></testsuite>'
        '<testsuite name="other" tests="300">'
        '<testcase name="duplicate"/>'
        '<testcase name="nested-marker"><system-out><skipped/></system-out></testcase>'
        '</testsuite><testcase name="orphan"/></testsuites>',
        encoding="utf-8",
    )
    namespaced = work / "namespaced.xml"
    namespaced.write_text(
        '<testsuite xmlns="urn:junit" xmlns:f="urn:other" tests="42" skipped="41">'
        '<testcase name="ok"><f:skipped/></testcase><f:testcase/>'
        '<testcase name="no"><skipped/><skipped/></testcase></testsuite>',
        encoding="utf-8",
    )
    empty = work / "empty.xml"
    empty.write_text(
        '<testsuites tests="12" skipped="12"><testsuite tests="8"/></testsuites>',
        encoding="utf-8",
    )
    all_skipped = work / "all-skipped.xml"
    all_skipped.write_text(
        '<testsuite tests="2"><testcase name="a"><skipped/></testcase>'
        '<testcase name="b"><skipped/></testcase></testsuite>',
        encoding="utf-8",
    )
    return executed, namespaced, empty, all_skipped


def _inject_faults(work: Path, executed: Path) -> tuple[Path, ...]:
    data = executed.read_bytes()
    truncated = work / "truncated.xml"
    rng = random.Random(13476)
    truncated.write_bytes(data[:-rng.randint(1, len(b"</testsuites>") - 1)])
    deep = work / "depth.xml"
    deep.write_bytes(b"<testsuite>" * (MAX_DEPTH + 1) + b"</testsuite>" * (MAX_DEPTH + 1))
    dtd = work / "dtd.xml"
    dtd.write_bytes(b"<!DOCTYPE testsuite><testsuite><testcase/></testsuite>")
    return truncated, deep, dtd, work / "missing.xml"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".junit-dst-", dir=root) as tmp:
        work = Path(tmp)
        executed, namespaced, empty, all_skipped = _fixtures(work)
        ran = ("executed", 6, 1, 5)
        none = ("empty", 0, 0, 0)
        skipped = ("all-skipped", 2, 2, 0)
        invalid = ("invalid", None, None, None)
        _check_batch((executed, namespaced), (ran, ("executed", 2, 1, 1)), 0)
        _check_batch((empty,), (none,), 1)
        _check_batch((all_skipped,), (skipped,), 1)
        faults = _inject_faults(work, executed)
        _check_batch((executed, *faults), (ran, *(invalid for _ in faults)), 1)
        _check_batch((executed, empty, all_skipped), (ran, none, skipped), 1)
        assert "all-skipped" in _invoke(["--strict", str(all_skipped)], 1)
        help_text = _invoke(["--help"], 0)
        assert all(flag in help_text for flag in ("--json", "--strict", "--out"))
        assert _invoke([], 2) == ""
        output = work / "nested" / "result.json"
        args = ["--json", "--strict", str(executed), str(empty)]
        assert _invoke([*args, "--out", str(output)], 1) == ""
        assert output.read_text(encoding="utf-8") == _invoke(args, 1)
        before = executed.read_bytes()
        assert _invoke(["--out", str(executed), str(executed)], 2) == ""
        assert executed.read_bytes() == before


if __name__ == "__main__":
    raise SystemExit(main())
