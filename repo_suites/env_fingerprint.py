from __future__ import annotations

import argparse
import hashlib
import io
import json
import platform
import re
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon, sha256_text

SCHEMA = 1
FILENAME = "env-fingerprint.json"
MAX_DEPENDENCIES = 128
MAX_PATH_CHARS = 512
CHUNK_BYTES = 1 << 20
MAX_HASH_BYTES = 256 * CHUNK_BYTES
MAX_RECORD_BYTES = 1 << 20
INTERPRETER_FIELDS = ("implementation", "version", "platform", "machine", "cache_tag", "sha256")


def _report_flags(parser: argparse.ArgumentParser, inherited: bool = False) -> None:
    defaults = argparse.SUPPRESS if inherited else False
    parser.add_argument("--json", action="store_true", default=defaults, help="print canonical JSON")
    parser.add_argument("--strict", action="store_true", default=defaults, help="exit 1 on drift or missing evidence")
    parser.add_argument("--out", type=Path, default=argparse.SUPPRESS if inherited else None,
                        help="write canonical JSON to this path")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.env_fingerprint",
        description="Record and compare run environment fingerprints.",
    )
    _report_flags(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="capture the current interpreter and supplied environment evidence")
    _report_flags(record, inherited=True)
    record.add_argument("run_dir", type=Path, nargs="?", help=f"store {FILENAME} in this run directory")
    record.add_argument("--root", type=Path, default=Path.cwd(), help="root for dependency files")
    record.add_argument("--dependency", action="append", default=None, metavar="PATH",
                        help="relative dependency file to hash (repeatable; default: uv.lock)")
    record.add_argument("--image-digest", help="observed immutable image digest (sha256:<64 hex digits>)")
    compare = commands.add_parser("diff", help="compare two fingerprints")
    _report_flags(compare, inherited=True)
    compare.add_argument("left", type=Path, help="baseline run directory or fingerprint file")
    compare.add_argument("right", type=Path, help="candidate run directory or fingerprint file")
    return parser


def _digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _image_digest(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("sha256:") and _digest(value[7:])


def _dependency_names(paths: Sequence[str]) -> tuple[str, ...]:
    if not 0 < len(paths) <= MAX_DEPENDENCIES:
        raise ValueError(f"expected 1 to {MAX_DEPENDENCIES} dependency files")
    names = []
    for raw in paths:
        path = Path(raw)
        name = path.as_posix()
        if path.is_absolute() or ".." in path.parts or name == "." or len(name) > MAX_PATH_CHARS:
            raise ValueError("dependency paths must be relative files within --root")
        names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("duplicate dependency file")
    return tuple(sorted(names))


def _hash_file(path: Path) -> str | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_HASH_BYTES:
            return None
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for _ in range(MAX_HASH_BYTES // CHUNK_BYTES + 1):
                block = stream.read(CHUNK_BYTES)
                if not block:
                    return digest.hexdigest()
                digest.update(block)
    except OSError:
        return None
    return None


def _interpreter() -> dict[str, str | None]:
    return {
        "implementation": sys.implementation.name,
        "version": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "cache_tag": sys.implementation.cache_tag,
        "sha256": _hash_file(Path(sys.executable)),
    }


def _record(interpreter: dict[str, Any], image: str | None, dependencies: dict[str, Any]) -> dict[str, Any]:
    core = {"schema": SCHEMA, "interpreter": interpreter, "image_digest": image, "dependencies": dependencies}
    findings = [f"interpreter.{key}: unavailable" for key in INTERPRETER_FIELDS if not interpreter[key]]
    if image is None:
        findings.append("image_digest: unavailable")
    findings.extend(f"dependencies.{name}: unavailable" for name in sorted(dependencies) if dependencies[name] is None)
    return {**core, "sha256": sha256_text(canon(core)), "ok": not findings, "findings": findings}


def record_fingerprint(root: Path, dependency_paths: Sequence[str], image_digest: str | None) -> dict[str, Any]:
    assert isinstance(root, Path)
    if image_digest is not None and not _image_digest(image_digest):
        raise ValueError("expected an immutable sha256 image digest")
    names = _dependency_names(dependency_paths)
    dependencies = {name: _hash_file(root / name) for name in names}
    return _record(_interpreter(), image_digest, dependencies)


def _validate_record(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != SCHEMA:
        raise ValueError("unsupported fingerprint schema")
    interpreter = value.get("interpreter")
    if not isinstance(interpreter, dict) or set(interpreter) != set(INTERPRETER_FIELDS):
        raise ValueError("invalid interpreter fields")
    for key in INTERPRETER_FIELDS:
        item = interpreter[key]
        if item is not None and (not isinstance(item, str) or not 0 < len(item) <= MAX_PATH_CHARS):
            raise ValueError(f"invalid interpreter {key}")
    if interpreter["sha256"] is not None and not _digest(interpreter["sha256"]):
        raise ValueError("invalid interpreter hash")
    image = value.get("image_digest")
    if image is not None and not _image_digest(image):
        raise ValueError("invalid image digest")
    dependencies = value.get("dependencies")
    if not isinstance(dependencies, dict) or set(_dependency_names(tuple(dependencies))) != set(dependencies):
        raise ValueError("invalid dependency paths")
    if any(item is not None and not _digest(item) for item in dependencies.values()):
        raise ValueError("invalid dependency hash")
    expected = _record(interpreter, image, dependencies)
    if type(value.get("ok")) is not bool or value != expected:
        raise ValueError("fingerprint content or hash does not match its record")
    return expected


def _snapshot_path(path: Path) -> Path:
    return path / FILENAME if path.is_dir() else path


def load_fingerprint(path: Path) -> dict[str, Any]:
    with _snapshot_path(path).open("rb") as stream:
        data = stream.read(MAX_RECORD_BYTES + 1)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError("fingerprint exceeds size limit")
    return _validate_record(json.loads(data))


def _delta(left: dict[str, Any], right: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
    assert len(left) <= MAX_DEPENDENCIES and len(right) <= MAX_DEPENDENCIES
    changes = []
    for key in sorted(left.keys() | right.keys()):
        before, after = left.get(key), right.get(key)
        if key in left and key in right and before == after:
            continue
        kind = "added" if key not in left else "removed" if key not in right else "changed"
        changes.append({"field": prefix + key, "kind": kind, "before": before, "after": after})
    return changes


def diff_fingerprints(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    left, right = _validate_record(left), _validate_record(right)
    changes = _delta(left["interpreter"], right["interpreter"], "interpreter.")
    changes.extend(_delta({"image_digest": left["image_digest"]}, {"image_digest": right["image_digest"]}, ""))
    changes.extend(_delta(left["dependencies"], right["dependencies"], "dependencies."))
    findings = [f"{side}: {finding}" for side, record in (("left", left), ("right", right))
                for finding in record["findings"]]
    return {"schema": SCHEMA, "left_sha256": left["sha256"], "right_sha256": right["sha256"],
            "changes": changes, "findings": findings, "ok": not changes and not findings}


def _text_report(report: dict[str, Any]) -> str:
    lines = [f"ok={report['ok']}"]
    if "changes" in report:
        lines.extend((f"left_sha256={report['left_sha256']}", f"right_sha256={report['right_sha256']}"))
        lines.extend(f"{row['kind']} {row['field']}: {canon(row['before'])} -> {canon(row['after'])}"
                     for row in report["changes"])
    else:
        lines.append(f"sha256={report['sha256']}")
        lines.extend(f"interpreter.{key}={canon(report['interpreter'][key])}" for key in INTERPRETER_FIELDS)
        lines.append(f"image_digest={canon(report['image_digest'])}")
        lines.extend(f"dependencies.{key}={canon(value)}" for key, value in sorted(report["dependencies"].items()))
    lines.extend(report["findings"])
    return "\n".join(lines)


def _write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(text)
    except FileExistsError:
        with path.open("rb") as stream:
            existing = stream.read(MAX_RECORD_BYTES + 1)
        if existing != text.encode("utf-8"):
            raise ValueError(f"refusing to replace existing report: {path}") from None


def _execute(args: argparse.Namespace) -> int:
    destinations = []
    if args.command == "record":
        report = record_fingerprint(args.root, args.dependency or ["uv.lock"], args.image_digest)
        if args.run_dir is not None:
            destinations.append(args.run_dir / FILENAME)
    else:
        assert args.command == "diff"
        report = diff_fingerprints(load_fingerprint(args.left), load_fingerprint(args.right))
    if args.out is not None:
        destinations.append(args.out)
    text = canon(report) + "\n"
    assert len(text.encode("utf-8")) <= MAX_RECORD_BYTES
    for path in destinations:
        _write_report(path, text)
    sys.stdout.write(text if args.json else _text_report(report) + "\n")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_records(root: Path) -> None:
    lock = root / "uv.lock"
    lock.write_bytes(b"version=1\n")
    (root / "requirements.txt").write_bytes(b"example==1\n")
    image = "sha256:" + "a" * 64
    first = record_fingerprint(root, ("uv.lock", "requirements.txt"), image)
    assert first["ok"] and first["dependencies"]["uv.lock"] == hashlib.sha256(b"version=1\n").hexdigest()
    assert first == record_fingerprint(root, ("requirements.txt", "uv.lock"), image)
    assert diff_fingerprints(first, first)["ok"]
    lock.write_bytes(b"version=2\n")
    (root / "new.lock").write_bytes(b"new\n")
    with patch.object(sys.modules[__name__], "_interpreter", return_value={**first["interpreter"], "version": "3.99"}):
        second = record_fingerprint(root, ("uv.lock", "new.lock"), "sha256:" + "b" * 64)
    changes = diff_fingerprints(first, second)["changes"]
    assert [(row["field"], row["kind"]) for row in changes] == [
        ("interpreter.version", "changed"), ("image_digest", "changed"), ("dependencies.new.lock", "added"),
        ("dependencies.requirements.txt", "removed"), ("dependencies.uv.lock", "changed"),
    ]
    with patch.object(Path, "open", side_effect=PermissionError("simulated read fault")):
        broken = record_fingerprint(root, ("uv.lock",), None)
    assert not broken["ok"] and broken["dependencies"]["uv.lock"] is None
    assert not diff_fingerprints(broken, broken)["ok"]
    assert not diff_fingerprints(first, broken)["ok"]


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--strict" in output and "--json" in output and "--out" in output and not errors
    flags = ("--root", str(root), "--image-digest", "sha256:" + "a" * 64)
    run = root / "run"
    extra = root / "nested" / "snapshot.json"
    args = ("record", str(run), *flags, "--strict", "--json", "--out", str(extra))
    code, output, errors = _capture(args)
    assert code == 0 and not errors and json.loads(output)["ok"]
    assert output == extra.read_text() == (run / FILENAME).read_text()
    assert _capture(args) == (0, output, "")
    assert load_fingerprint(run) == json.loads(output)
    code, output, errors = _capture(("--json", "diff", str(run), str(extra), "--strict"))
    assert code == 0 and not errors and json.loads(output)["changes"] == []
    diff_out = root / "diff.json"
    code, output, errors = _capture(("diff", str(run), str(extra), "--out", str(diff_out)))
    assert code == 0 and not errors and "ok=True" in output and json.loads(diff_out.read_text())["ok"]
    (root / "uv.lock").write_bytes(b"drift\n")
    assert _capture(args)[0] == 2
    assert load_fingerprint(run) == load_fingerprint(extra)
    other = root / "other"
    assert _capture(("record", str(other), *flags, "--strict"))[0] == 0
    compare = ("diff", str(run), str(other), "--json")
    code, output, errors = _capture((*compare, "--strict"))
    assert code == 1 and not errors and not json.loads(output)["ok"]
    assert _capture(compare)[0] == 0
    incomplete = ("record", "--root", str(root), "--dependency", "missing.lock", "--json")
    code, output, errors = _capture((*incomplete, "--strict"))
    assert code == 1 and not errors and len(json.loads(output)["findings"]) == 2
    assert _capture(incomplete)[0] == 0
    corrupt = root / "corrupt.json"
    tampered = load_fingerprint(run)
    tampered["dependencies"]["uv.lock"] = "0" * 64
    corrupt.write_text(canon(tampered))
    for invalid in (("diff", str(run), str(corrupt)), ("diff", str(run), str(root / "absent")),
                    ("record", "--image-digest", "latest"), ("record", "--dependency", "../uv.lock"),
                    ("record", "--dependency", "uv.lock", "--dependency", "./uv.lock")):
        code, output, errors = _capture(invalid)
        assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    interpreter = {"implementation": "cpython", "version": "3.12.1", "platform": "linux", "machine": "aarch64",
                   "cache_tag": "cpython-312", "sha256": "1" * 64}
    with patch.object(sys.modules[__name__], "_interpreter", return_value=interpreter):
        _dst_records(root)
        _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
