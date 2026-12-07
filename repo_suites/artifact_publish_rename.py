from __future__ import annotations

import argparse
import errno
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Any

from .rt_common import canon

PAYLOAD = b"repo-suites rename probe\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.artifact_publish_rename",
        description="Probe atomic file replacement between two existing directories. No copy fallback.",
    )
    parser.add_argument("--staging", "--staging-dir", type=Path, required=True, help="source directory")
    parser.add_argument("--output", "--output-dir", type=Path, required=True, help="publication directory")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the probe or cleanup fails")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _reserve(directory: Path, payload: bytes, owned: list[Path]) -> Path:
    assert len(owned) < 2
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".rename-probe-", delete=False) as file:
        path = Path(file.name)
        owned.append(path)
        file.write(payload)
    return path


def _cleanup(owned: list[Path]) -> dict[str, int | None]:
    assert len(owned) <= 2
    errors = {}
    for path in reversed(owned):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            errors[str(path)] = exc.errno
    return errors


def _status(phase: str, number: int | None) -> str:
    if phase == "rename" and number == errno.EXDEV:
        return "cross_device"
    if number in (errno.EACCES, errno.EPERM):
        return "permission_denied"
    return "io_error"


def probe(staging: Path, output: Path, rename: Callable[[Path, Path], None] = os.replace) -> dict[str, Any]:
    assert isinstance(staging, Path) and isinstance(output, Path)
    owned: list[Path] = []
    number = None
    status = "ok"
    phase = "create_staging"
    try:
        source = _reserve(staging, PAYLOAD, owned)
        phase = "reserve_output"
        target = _reserve(output, b"", owned)
        phase = "rename"
        rename(source, target)
        owned.remove(source)
    except OSError as exc:
        number = exc.errno
        status = _status(phase, number)
    finally:
        cleanup_errors = _cleanup(owned)
    if status == "ok" and cleanup_errors:
        phase, status = "cleanup", "cleanup_failed"
    return {
        "schema": 1, "ok": status == "ok", "staging": str(staging), "output": str(output),
        "phase": phase, "status": status, "errno": number, "cleanup_errors": cleanup_errors,
    }


def _text(report: dict[str, Any]) -> str:
    name = errno.errorcode.get(report["errno"], report["errno"])
    text = f"{report['staging']} -> {report['output']}: {report['status']} (phase={report['phase']})"
    if name is not None:
        text += f" errno={name}"
    if report["cleanup_errors"]:
        text += f" cleanup_errors={canon(report['cleanup_errors'])}"
    return text


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = probe(args.staging, args.output)
    text = canon(report) if args.json else _text(report)
    if args.out is None:
        print(text)
    else:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_renames(staging: Path, output: Path) -> None:
    def publish(source: Path, target: Path) -> None:
        assert source.parent == staging and target.parent == output
        assert source.read_bytes() == PAYLOAD and target.read_bytes() == b""
        os.replace(source, target)
        assert not source.exists() and target.read_bytes() == PAYLOAD

    success = probe(staging, output, publish)
    assert success["ok"] and success["status"] == "ok" and success["phase"] == "rename"
    assert success["errno"] is None and not success["cleanup_errors"]
    for number, expected in (
        (errno.EXDEV, "cross_device"), (errno.EACCES, "permission_denied"),
        (errno.EPERM, "permission_denied"), (errno.EIO, "io_error"),
    ):
        def fail(source: Path, target: Path, code: int = number) -> None:
            assert source.parent == staging and target.parent == output
            raise OSError(code, os.strerror(code))

        report = probe(staging, output, fail)
        assert not report["ok"] and report["status"] == expected and report["phase"] == "rename"
        assert report["errno"] == number and not report["cleanup_errors"]
        assert errno.errorcode[number] in _text(report)


def _dst_cli(root: Path, staging: Path, output: Path) -> None:
    stream = StringIO()
    with redirect_stdout(stream):
        try:
            main(("--help",))
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help did not exit")
    assert "--staging" in stream.getvalue() and "--output" in stream.getvalue()
    args = ("--staging", str(staging), "--output", str(output))
    stream = StringIO()
    with redirect_stdout(stream):
        assert main((*args, "--strict")) == 0
    assert ": ok (phase=rename)" in stream.getvalue()
    path = root / "reports" / "probe.json"
    stream = StringIO()
    with redirect_stdout(stream):
        assert main((*args, "--strict", "--json", "--out", str(path))) == 0
    text = path.read_text(encoding="utf-8")
    assert stream.getvalue() == "" and text == canon(probe(staging, output)) + "\n"
    for flags, code in (((), 0), (("--strict",), 1)):
        stream = StringIO()
        with redirect_stdout(stream):
            assert main(("--staging", str(staging), "--output", str(root / "absent"), "--json", *flags)) == code
        failure = json.loads(stream.getvalue())
        assert not failure["ok"] and failure["phase"] == "reserve_output"
        assert failure["errno"] == errno.ENOENT and not failure["cleanup_errors"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        base = Path(raw).resolve()
        staging, output = base / "staging", base / "output"
        for directory in (staging, output):
            directory.mkdir()
            (directory / "artifact").write_bytes(b"keep")
        _dst_renames(staging, output)
        assert probe(output, output)["ok"]
        _dst_cli(base, staging, output)
        for directory in (staging, output):
            artifact = directory / "artifact"
            assert tuple(islice(directory.iterdir(), 2)) == (artifact,)
            assert artifact.read_bytes() == b"keep"


if __name__ == "__main__":
    raise SystemExit(main())
