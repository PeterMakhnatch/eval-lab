from __future__ import annotations

import argparse
import json
import platform
import re
import sys
import sysconfig
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_INPUT_BYTES = 1 << 20
MAX_LINES = 4096
MAX_REQUIREMENTS = 512
MAX_DIRECTORY_ENTRIES = 8192
MAX_WHEELS = 4096
DIMENSIONS = ("interpreter", "abi", "platform")
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
VERSION = r"[A-Za-z0-9][A-Za-z0-9!+._-]*"
PIN = re.compile(rf"({NAME})(?:\[[A-Za-z0-9._,-]+\])?\s*==\s*({VERSION})")
TAG = re.compile(r"[a-z0-9_]+")
ARTIFACT_NAME = re.compile(r"[A-Za-z0-9_.]+")
ARTIFACT_VERSION = re.compile(r"[A-Za-z0-9!+._]+")
BUILD = re.compile(r"[0-9][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Pin:
    name: str
    version: str
    line: int


@dataclass(frozen=True)
class Seat:
    interpreters: frozenset[str]
    abis: frozenset[str]
    platforms: frozenset[str]


@dataclass(frozen=True)
class Wheel:
    filename: str
    name: str
    version: str
    interpreters: frozenset[str]
    abis: frozenset[str]
    platforms: frozenset[str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.offline_wheel_match",
        description="Check pinned requirements against local wheel filenames without network access.",
    )
    parser.add_argument("requirements", type=Path, help="requirements file containing name==version pins")
    parser.add_argument("wheelhouse", type=Path, help="directory containing wheel files")
    parser.add_argument(
        "--python-tag",
        dest="python_tags",
        action="append",
        help="supported seat interpreter tag; repeat to override the complete default set",
    )
    parser.add_argument(
        "--abi-tag",
        dest="abi_tags",
        action="append",
        help="supported seat ABI tag; repeat to override the complete default set",
    )
    parser.add_argument(
        "--platform-tag",
        dest="platform_tags",
        action="append",
        help="supported seat platform tag; repeat to override the complete default set",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when any pin has no compatible wheel")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _normalized_name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _normalized_version(raw: str) -> str:
    return raw.lower().replace("_", "-")


def _tag(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")


def _default_interpreters() -> frozenset[str]:
    major, minor = sys.version_info[:2]
    implementation = {"cpython": "cp", "pypy": "pp"}.get(
        sys.implementation.name, _tag(sys.implementation.name)
    )
    assert implementation
    return frozenset((f"py{major}", f"py{major}{minor}", f"{implementation}{major}{minor}"))


def _default_abis() -> frozenset[str]:
    tags = {"none"}
    if sys.implementation.name == "cpython":
        major, minor = sys.version_info[:2]
        flags = _tag(str(sysconfig.get_config_var("ABIFLAGS") or ""))
        tags.update((f"cp{major}{minor}{flags}", "abi3"))
    else:
        soabi = sysconfig.get_config_var("SOABI")
        if soabi:
            tags.add(_tag(str(soabi)))
    return frozenset(tags)


def _linux_platforms(current: str) -> set[str]:
    tags: set[str] = set()
    libc, release = platform.libc_ver()
    if libc != "glibc" or not current.startswith("linux_"):
        return tags
    arch = current.removeprefix("linux_")
    try:
        major_text, minor_text = release.split(".", 1)
        major, minor = int(major_text), int(minor_text)
    except ValueError:
        return tags
    if major != 2 or not 0 <= minor <= 256:
        return tags
    for version_minor in range(5, minor + 1):
        tags.add(f"manylinux_2_{version_minor}_{arch}")
    if minor >= 5 and arch in {"x86_64", "i686"}:
        tags.add(f"manylinux1_{arch}")
    if minor >= 12 and arch in {"x86_64", "i686"}:
        tags.add(f"manylinux2010_{arch}")
    if minor >= 17 and arch in {"x86_64", "i686", "aarch64", "ppc64le", "s390x"}:
        tags.add(f"manylinux2014_{arch}")
    assert len(tags) <= 256
    return tags


def _default_platforms() -> frozenset[str]:
    current = _tag(sysconfig.get_platform())
    assert current
    return frozenset({"any", current, *_linux_platforms(current)})


def default_seat() -> Seat:
    return Seat(_default_interpreters(), _default_abis(), _default_platforms())


def _override_tags(values: Sequence[str] | None, defaults: frozenset[str], label: str) -> frozenset[str]:
    if values is None:
        return defaults
    assert len(values) <= 256
    tags = set()
    for value in values:
        normalized = value.lower()
        if not TAG.fullmatch(normalized):
            raise ValueError(f"invalid {label} tag: {value}")
        tags.add(normalized)
    if not tags:
        raise ValueError(f"expected at least one {label} tag")
    return frozenset(tags)


def select_seat(args: argparse.Namespace) -> Seat:
    defaults = default_seat()
    return Seat(
        _override_tags(args.python_tags, defaults.interpreters, "interpreter"),
        _override_tags(args.abi_tags, defaults.abis, "ABI"),
        _override_tags(args.platform_tags, defaults.platforms, "platform"),
    )


def _logical_lines(text: str) -> list[tuple[int, str]]:
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        raise ValueError(f"requirements exceed {MAX_LINES} lines")
    records: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 1
    for number, raw in enumerate(lines, 1):
        line = re.sub(r"(?:^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        if not pending:
            start = number
        continued = line.endswith("\\")
        pending.append(line[:-1].rstrip() if continued else line)
        if not continued:
            records.append((start, " ".join(pending)))
            pending.clear()
    if pending:
        raise ValueError(f"line {start}: unfinished requirements continuation")
    assert len(records) <= MAX_LINES
    return records


def _parse_pin(line_number: int, raw: str) -> Pin | None:
    if raw == "--require-hashes":
        return None
    if raw.startswith("-"):
        raise ValueError(f"line {line_number}: unsupported requirements directive")
    expression = re.split(r"\s+--hash(?:=|\s+)", raw, maxsplit=1)[0].strip()
    if ";" in expression:
        raise ValueError(f"line {line_number}: environment markers are not supported")
    match = PIN.fullmatch(expression)
    if match is None:
        raise ValueError(f"line {line_number}: expected an exact name==version pin")
    return Pin(_normalized_name(match[1]), match[2], line_number)


def _read_requirements(path: Path) -> list[Pin]:
    with path.open("rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"requirements exceed {MAX_INPUT_BYTES} bytes")
    pins: list[Pin] = []
    names: set[str] = set()
    for line_number, raw in _logical_lines(data.decode("utf-8")):
        pin = _parse_pin(line_number, raw)
        if pin is None:
            continue
        if pin.name in names:
            raise ValueError(f"line {line_number}: duplicate requirement for {pin.name}")
        names.add(pin.name)
        pins.append(pin)
        if len(pins) > MAX_REQUIREMENTS:
            raise ValueError(f"requirements exceed {MAX_REQUIREMENTS} pins")
    return pins


def _wheel_tags(raw: str, filename: str, label: str) -> frozenset[str]:
    tags = raw.lower().split(".")
    if not tags or any(not TAG.fullmatch(tag) for tag in tags):
        raise ValueError(f"invalid {label} tags in wheel filename: {filename}")
    return frozenset(tags)


def _parse_wheel(path: Path) -> Wheel:
    filename = path.name
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6):
        raise ValueError(f"invalid wheel filename: {filename}")
    distribution, version = parts[:2]
    if not ARTIFACT_NAME.fullmatch(distribution) or not ARTIFACT_VERSION.fullmatch(version):
        raise ValueError(f"invalid wheel name or version: {filename}")
    if len(parts) == 6 and not BUILD.fullmatch(parts[2]):
        raise ValueError(f"invalid wheel build tag: {filename}")
    python_raw, abi_raw, platform_raw = parts[-3:]
    return Wheel(
        filename,
        _normalized_name(distribution),
        _normalized_version(version),
        _wheel_tags(python_raw, filename, "interpreter"),
        _wheel_tags(abi_raw, filename, "ABI"),
        _wheel_tags(platform_raw, filename, "platform"),
    )


def _scan_wheelhouse(root: Path) -> tuple[dict[str, set[str]], dict[tuple[str, str], list[Wheel]]]:
    if not root.is_dir():
        raise ValueError(f"not a wheelhouse directory: {root}")
    entries = list(islice(root.iterdir(), MAX_DIRECTORY_ENTRIES + 1))
    if len(entries) > MAX_DIRECTORY_ENTRIES:
        raise ValueError(f"wheelhouse exceeds {MAX_DIRECTORY_ENTRIES} directory entries")
    paths = sorted(path for path in entries if path.is_file() and path.suffix == ".whl")
    if len(paths) > MAX_WHEELS:
        raise ValueError(f"wheelhouse exceeds {MAX_WHEELS} wheels")
    versions: dict[str, set[str]] = {}
    indexed: dict[tuple[str, str], list[Wheel]] = {}
    for path in paths:
        wheel = _parse_wheel(path)
        versions.setdefault(wheel.name, set()).add(wheel.version)
        indexed.setdefault((wheel.name, wheel.version), []).append(wheel)
    assert sum(len(items) for items in indexed.values()) == len(paths)
    return versions, indexed


def _mismatches(wheel: Wheel, seat: Seat) -> list[str]:
    available = (wheel.interpreters, wheel.abis, wheel.platforms)
    supported = (seat.interpreters, seat.abis, seat.platforms)
    return [
        dimension
        for dimension, wheel_tags, seat_tags in zip(DIMENSIONS, available, supported, strict=True)
        if wheel_tags.isdisjoint(seat_tags)
    ]


def _candidate(wheel: Wheel, seat: Seat) -> dict[str, Any]:
    return {
        "wheel": wheel.filename,
        "interpreter_tags": sorted(wheel.interpreters),
        "abi_tags": sorted(wheel.abis),
        "platform_tags": sorted(wheel.platforms),
        "mismatches": _mismatches(wheel, seat),
    }


def _match_pin(
    pin: Pin,
    versions: dict[str, set[str]],
    indexed: dict[tuple[str, str], list[Wheel]],
    seat: Seat,
) -> dict[str, Any]:
    wheels = indexed.get((_normalized_name(pin.name), _normalized_version(pin.version)), [])
    candidates = [_candidate(wheel, seat) for wheel in wheels]
    matches = sorted(row["wheel"] for row in candidates if not row["mismatches"])
    if matches:
        status = "matched"
    elif candidates:
        status = "tag_mismatch"
    else:
        status = "version_absent"
    mismatches = [
        dimension
        for dimension in DIMENSIONS
        if any(dimension in row["mismatches"] for row in candidates)
    ]
    return {
        "name": pin.name,
        "version": pin.version,
        "line": pin.line,
        "status": status,
        "selected_wheel": matches[0] if matches else None,
        "mismatches": mismatches,
        "available_versions": sorted(versions.get(pin.name, set())),
        "candidates": candidates,
    }


def build_report(requirements: Path, wheelhouse: Path, seat: Seat | None = None) -> dict[str, Any]:
    assert isinstance(requirements, Path) and isinstance(wheelhouse, Path)
    selected_seat = default_seat() if seat is None else seat
    pins = _read_requirements(requirements)
    versions, indexed = _scan_wheelhouse(wheelhouse)
    rows = [_match_pin(pin, versions, indexed, selected_seat) for pin in pins]
    summary = {
        "requirements": len(rows),
        "wheels": sum(len(items) for items in indexed.values()),
        "matched": sum(row["status"] == "matched" for row in rows),
        "version_absent": sum(row["status"] == "version_absent" for row in rows),
        "tag_mismatch": sum(row["status"] == "tag_mismatch" for row in rows),
    }
    assert sum(summary[key] for key in ("matched", "version_absent", "tag_mismatch")) == len(rows)
    return {
        "schema": SCHEMA,
        "ok": summary["matched"] == len(rows),
        "requirements_path": str(requirements),
        "wheelhouse_path": str(wheelhouse),
        "seat": {
            "interpreter_tags": sorted(selected_seat.interpreters),
            "abi_tags": sorted(selected_seat.abis),
            "platform_tags": sorted(selected_seat.platforms),
        },
        "summary": summary,
        "pins": rows,
    }


def format_text(report: dict[str, Any]) -> str:
    seat = report["seat"]
    lines = [
        f"seat interpreter={','.join(seat['interpreter_tags'])} "
        f"abi={','.join(seat['abi_tags'])} platform={','.join(seat['platform_tags'])}"
    ]
    for row in report["pins"]:
        requirement = f"{row['name']}=={row['version']}"
        if row["status"] == "matched":
            lines.append(f"MATCHED {requirement} wheel={row['selected_wheel']}")
        elif row["status"] == "version_absent":
            available = ",".join(row["available_versions"]) or "none"
            lines.append(f"VERSION_ABSENT {requirement} available={available}")
        else:
            lines.append(f"TAG_MISMATCH {requirement} dimensions={','.join(row['mismatches'])}")
    summary = report["summary"]
    lines.append(
        f"requirements={summary['requirements']} wheels={summary['wheels']} "
        f"matched={summary['matched']} version_absent={summary['version_absent']} "
        f"tag_mismatch={summary['tag_mismatch']} ok={report['ok']}"
    )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: dict[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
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
        report = build_report(args.requirements, args.wheelhouse, select_seat(args))
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Any) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert type(code) is int
    return code, output.getvalue(), errors.getvalue()


def _write_wheel(root: Path, filename: str) -> None:
    assert filename.endswith(".whl")
    (root / filename).write_bytes(b"")


def _explicit_seat() -> Seat:
    return Seat(
        frozenset(("cp312", "py3")),
        frozenset(("abi3", "none")),
        frozenset(("any", "manylinux_2_17_x86_64")),
    )


def _fixtures(root: Path) -> tuple[Path, Path]:
    requirements = root / "requirements.txt"
    wheelhouse = root / "wheelhouse"
    wheelhouse.mkdir(parents=True)
    requirements.write_text(
        "alpha==1.0 \\\n  --hash=sha256:" + "0" * 64 + "\n"
        "beta[extra]==2.0\n"
        "missing==3.0\n"
        "wrong==4.0\n",
        encoding="utf-8",
    )
    for filename in (
        "alpha-1.0-py2.py3-none-any.whl",
        "beta-2.0-1-cp312-abi3-manylinux_2_17_x86_64.whl",
        "missing-2.9-py3-none-any.whl",
        "wrong-4.0-cp311-abi3-manylinux_2_17_x86_64.whl",
        "wrong-4.0-cp312-cp312-manylinux_2_17_x86_64.whl",
        "wrong-4.0-cp312-abi3-linux_x86_64.whl",
    ):
        _write_wheel(wheelhouse, filename)
    return requirements, wheelhouse


def _dst_report(root: Path) -> tuple[Path, Path]:
    requirements, wheelhouse = _fixtures(root)
    report = build_report(requirements, wheelhouse, _explicit_seat())
    assert not report["ok"] and report["summary"] == {
        "requirements": 4,
        "wheels": 6,
        "matched": 2,
        "version_absent": 1,
        "tag_mismatch": 1,
    }
    rows = {row["name"]: row for row in report["pins"]}
    assert rows["alpha"]["selected_wheel"] == "alpha-1.0-py2.py3-none-any.whl"
    assert rows["missing"]["status"] == "version_absent"
    assert rows["missing"]["available_versions"] == ["2.9"]
    assert rows["wrong"]["status"] == "tag_mismatch"
    assert rows["wrong"]["mismatches"] == ["interpreter", "abi", "platform"]
    candidates = {row["wheel"]: row for row in rows["wrong"]["candidates"]}
    expected = {
        "wrong-4.0-cp311-abi3-manylinux_2_17_x86_64.whl": ["interpreter"],
        "wrong-4.0-cp312-cp312-manylinux_2_17_x86_64.whl": ["abi"],
        "wrong-4.0-cp312-abi3-linux_x86_64.whl": ["platform"],
    }
    assert {name: row["mismatches"] for name, row in candidates.items()} == expected
    happy = root / "happy.txt"
    happy.write_text("alpha==1.0\nbeta==2.0\n", encoding="utf-8")
    first = build_report(happy, wheelhouse, _explicit_seat())
    second = build_report(happy, wheelhouse, _explicit_seat())
    assert first["ok"] and canon(first) == canon(second)
    return requirements, wheelhouse


def _dst_faults(root: Path, requirements: Path, wheelhouse: Path) -> None:
    malformed_root = root / "malformed"
    malformed_root.mkdir()
    malformed_house = malformed_root / "wheels"
    malformed_house.mkdir()
    _write_wheel(malformed_house, "broken.whl")
    try:
        build_report(requirements, malformed_house, _explicit_seat())
    except ValueError as exc:
        assert "invalid wheel filename" in str(exc)
    else:
        raise AssertionError("malformed wheel must fail")
    argv = (str(requirements), str(wheelhouse), "--json")
    with patch("repo_suites.offline_wheel_match._read_requirements", side_effect=OSError("injected read failure")):
        code, output, errors = _capture(lambda: main(argv))
    assert code == 2 and output == "" and "injected read failure" in errors


def _tag_arguments() -> tuple[str, ...]:
    return (
        "--python-tag", "cp312", "--python-tag", "py3",
        "--abi-tag", "abi3", "--abi-tag", "none",
        "--platform-tag", "any", "--platform-tag", "manylinux_2_17_x86_64",
    )


def _dst_cli(root: Path, requirements: Path, wheelhouse: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--python-tag" in output and "--strict" in output
    argv = (str(requirements), str(wheelhouse), "--json", "--strict", *_tag_arguments())
    code, output, errors = _capture(lambda: main(argv))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert report["summary"]["version_absent"] == report["summary"]["tag_mismatch"] == 1
    code, output, errors = _capture(lambda: main(tuple(item for item in argv if item != "--strict")))
    assert code == 0 and errors == "" and not json.loads(output)["ok"]
    happy = root / "happy.txt"
    target = root / "nested" / "report.json"
    happy_argv = (str(happy), str(wheelhouse), "--json", "--strict", *_tag_arguments(), "--out", str(target))
    code, output, errors = _capture(lambda: main(happy_argv))
    assert code == 0 and output == errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    text_argv = (str(requirements), str(wheelhouse), *_tag_arguments())
    code, output, errors = _capture(lambda: main(text_argv))
    assert code == 0 and errors == "" and "VERSION_ABSENT" in output and "TAG_MISMATCH" in output
    invalid = root / "invalid.txt"
    invalid.write_text("alpha>=1.0\n", encoding="utf-8")
    code, output, errors = _capture(lambda: main((str(invalid), str(wheelhouse))))
    assert code == 2 and output == "" and "expected an exact" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    requirements, wheelhouse = _dst_report(root)
    _dst_faults(root, requirements, wheelhouse)
    _dst_cli(root, requirements, wheelhouse)
    args = build_parser().parse_args(("requirements.txt", "wheels"))
    assert args.python_tags is None and args.abi_tags is None and args.platform_tags is None
    assert args.out is None and not args.json and not args.strict
    seat = default_seat()
    assert f"py{sys.version_info.major}" in seat.interpreters
    assert "none" in seat.abis and "any" in seat.platforms


if __name__ == "__main__":
    raise SystemExit(main())
