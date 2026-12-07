from __future__ import annotations

import argparse
import io
import json
import random
import tempfile
import warnings
import zlib
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TypedDict
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from .rt_common import canon

PREFIX = "META-INF/services/"
MAX_INPUTS = 1024
MAX_ENTRIES = 200_000
MAX_DESCRIPTOR_BYTES = 1 << 20
MAX_TOTAL_DESCRIPTOR_BYTES = 16 << 20


class Report(TypedDict):
    schema: int
    ok: bool
    input_count: int
    service_count: int
    lost_count: int
    lost_providers: dict[str, list[str]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.jar_service_provider_loss",
        description="List providers declared by input JARs but missing from the assembled JAR's service descriptors.",
    )
    parser.add_argument("--assembled", type=Path, required=True, metavar="JAR", help="assembled JAR to inspect")
    parser.add_argument(
        "--input", type=Path, required=True, action="extend", nargs="+", metavar="JAR",
        help="input JARs contributing service descriptors (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any provider is missing")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _read_providers(archive: ZipFile, entry: ZipInfo, providers: set[str]) -> None:
    if entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError(f"unsupported JAR compression for {entry.filename}")
    with archive.open(entry) as member, io.TextIOWrapper(member, encoding="utf-8") as lines:
        for line in lines:
            provider = line.partition("#")[0].strip(" \t\n")
            if provider:
                providers.add(provider)


def _collect(path: Path, services: dict[str, set[str]], remaining: int) -> int:
    assert 0 <= remaining <= MAX_TOTAL_DESCRIPTOR_BYTES
    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise ValueError(f"more than {MAX_ENTRIES} entries")
            seen: set[str] = set()
            for entry in entries:
                if not entry.filename.startswith(PREFIX):
                    continue
                service = entry.filename[len(PREFIX):]
                if not service or "/" in service:
                    continue
                if service in seen:
                    raise ValueError(f"duplicate service descriptor: {entry.filename}")
                seen.add(service)
                remaining -= entry.file_size + len(entry.filename.encode("utf-8"))
                if entry.file_size > MAX_DESCRIPTOR_BYTES or remaining < 0:
                    raise ValueError(f"service descriptor size limit exceeded at {entry.filename}")
                _read_providers(archive, entry, services.setdefault(service, set()))
    except (BadZipFile, EOFError, RuntimeError, ValueError, zlib.error) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return remaining


def compare(assembled: Path, inputs: Sequence[Path]) -> Report:
    if not 1 <= len(inputs) <= MAX_INPUTS:
        raise ValueError(f"expected 1 to {MAX_INPUTS} input JARs")
    expected: dict[str, set[str]] = {}
    actual: dict[str, set[str]] = {}
    remaining = MAX_TOTAL_DESCRIPTOR_BYTES
    for path in inputs:
        remaining = _collect(path, expected, remaining)
    _collect(assembled, actual, remaining)
    lost: dict[str, list[str]] = {}
    for service in sorted(expected):
        missing = expected[service].difference(actual.get(service, ()))
        if missing:
            lost[service] = sorted(missing)
    return Report(schema=1, ok=not lost, input_count=len(inputs), service_count=len(expected),
                  lost_count=sum(map(len, lost.values())), lost_providers=lost)


def _text(report: Report) -> str:
    lines = [f"Input services: {report['service_count']}; lost providers: {report['lost_count']}"]
    for service, providers in report["lost_providers"].items():
        lines.extend(f"{service}: missing {provider}" for provider in providers)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = compare(args.assembled, args.input)
        rendered = canon(report) if args.json else _text(report)
        if args.out is not None:
            if args.out.exists() and any(args.out.samefile(path) for path in (args.assembled, *args.input)):
                raise ValueError("--out must not overwrite a JAR under inspection")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


def _dst_jar(path: Path, entries: Sequence[tuple[str, bytes]], rng: random.Random) -> Path:
    assert len(entries) <= 16
    with ZipFile(path, "w") as archive:
        for name, data in rng.sample(entries, len(entries)):
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return path


def _dst_run(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_case(root: Path, inputs: tuple[Path, Path], assembled: Path, losses: dict[str, list[str]]) -> None:
    left, right = map(str, inputs)
    argv = ["--assembled", str(assembled), "--input", left, "--input", right]
    code, text, errors = _dst_run([*argv, "--json"])
    assert code == 0 and not errors
    report = json.loads(text)
    assert report["ok"] is (not losses) and report["lost_providers"] == losses
    assert report["lost_count"] == sum(map(len, losses.values()))
    assert report["input_count"] == 2 and report["service_count"] == 3
    assert text == canon(report) + "\n"
    out = root / "reports" / "loss.json"
    reverse = ["--assembled", str(assembled), "--input", right, left, "--strict", "--json"]
    assert _dst_run([*reverse, "--out", str(out)]) == (int(bool(losses)), text, "")
    assert out.read_text(encoding="utf-8") == text
    code, text, errors = _dst_run([*argv, "--strict"])
    assert code == int(bool(losses)) and not errors
    for service, providers in losses.items():
        for provider in providers:
            assert f"{service}: missing {provider}\n" in text


def _dst_invalid(root: Path, good: Path, rng: random.Random) -> None:
    broken = root / "broken.jar"
    broken.write_bytes(b"not a zip archive")
    name = PREFIX + "svc.Alpha"
    invalid = _dst_jar(root / "invalid.jar", [(name, b"impl.\xff\n")], rng)
    oversized = _dst_jar(root / "large.jar", [(name, bytes(MAX_DESCRIPTOR_BYTES + 1))], rng)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
        duplicate = _dst_jar(root / "duplicate.jar", [(name, b"a.One"), (name, b"a.Two")], rng)
    for bad in (broken, invalid, oversized, duplicate):
        for assembled, source in ((good, bad), (bad, good)):
            code, output, errors = _dst_run(["--assembled", str(assembled), "--input", str(source)])
            assert code == 2 and not output and str(bad) in errors
    before = good.read_bytes()
    assert _dst_run(["--assembled", str(good), "--input", str(good), "--out", str(good)])[0] == 2
    assert good.read_bytes() == before
    code, help_text, errors = _dst_run(["--help"])
    assert code == 0 and not errors and "--input" in help_text
    assert _dst_run(["--assembled", str(good)])[0] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(20261207)
    alpha, beta, gamma = (PREFIX + "svc." + name for name in ("Alpha", "Beta", "Gamma"))
    left = {alpha: b" # ignored\r\n\ta.One  # first\r\na.Shared\ra.One\n", beta: b"a.One"}
    right = {alpha: b"a.Shared\na.Two\n", gamma: "g.One\ng.Ünï".encode()}
    inert = [(PREFIX, b""), (PREFIX + "dir/nested", b"n.Hidden"), ("p/Impl.class", b"\xca\xfe")]
    overwrite = left | right
    clean = overwrite | {alpha: b"a.Two\na.One\na.Extra\na.Shared", PREFIX + "svc.Extra": b"x.Extra"}
    cases = (
        (clean, {}),
        (overwrite, {"svc.Alpha": ["a.One"]}),
        (right | left, {"svc.Alpha": ["a.Two"]}),
        ({beta: left[beta]}, {"svc.Alpha": ["a.One", "a.Shared", "a.Two"], "svc.Gamma": ["g.One", "g.Ünï"]}),
    )
    with tempfile.TemporaryDirectory(prefix="jar-provider-loss-", dir=root) as raw:
        tmp = Path(raw)
        a = _dst_jar(tmp / "a.jar", [*left.items(), *inert], rng)
        b = _dst_jar(tmp / "b.jar", list(right.items()), rng)
        for descriptors, losses in cases:
            assembled = _dst_jar(tmp / "assembled.jar", list(descriptors.items()), rng)
            _dst_case(tmp, (a, b), assembled, losses)
        _dst_invalid(tmp, a, rng)


if __name__ == "__main__":
    raise SystemExit(main())
