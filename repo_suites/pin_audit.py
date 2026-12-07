from __future__ import annotations

import argparse
import io
import json
import re
import tomllib
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path
from typing import Any

from .rt_common import canon

DEFAULT_AGE_DAYS = 7
MAX_BYTES = 16 * 1024 * 1024
MAX_FILES = 256
MAX_DIRECTORY_ENTRIES = 20_000
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
VERSION = r"[vV]?(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:[-_.]?(?:a|b|rc|alpha|beta|pre|preview|post|rev|r|dev)[-_.]?[0-9]*)|(?:-[0-9]+))*(?:\+[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*)?"
EXACT = re.compile(rf"({NAME})(?:\s*\[[^\]]+\])?\s*==\s*({VERSION})", re.I)
VERSION_RE = re.compile(VERSION, re.I)
SHA256 = re.compile(r"sha256:[0-9a-fA-F]{64}")
COMMIT = re.compile(r"[0-9a-fA-F]{40}")
Pin = tuple[str, str]
LockPins = dict[Pin, set[str]]
Finding = dict[str, str]


def _timestamp(raw: Any) -> datetime:
    if isinstance(raw, str):
        raw = datetime.fromisoformat(raw)
    if not isinstance(raw, datetime) or raw.tzinfo is None:
        raise ValueError("expected an ISO 8601 timestamp with a timezone")
    return raw.astimezone(UTC)


def _as_of(raw: str) -> datetime:
    try:
        return _timestamp(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _days(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a whole number of days") from exc
    if not 0 <= value <= 3650:
        raise argparse.ArgumentTypeError("age delay must be 0 to 3650 days")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pin_audit",
        description="Audit Python dependency pins, SHA-256 hashes and release age without network access.",
    )
    parser.add_argument("paths", nargs="*", type=Path, help="manifest or lock paths relative to root")
    parser.add_argument("--root", type=Path, default=Path("."), help="project root (default: current directory)")
    parser.add_argument("--min-age-days", type=_days, help="override uv exclude-newer (default: 7 days)")
    parser.add_argument("--as-of", type=_as_of, help="UTC audit time, as an ISO 8601 timestamp")
    parser.add_argument("--strict", action="store_true", help="also fail on unavailable release-age evidence")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _read(path: Path) -> str:
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path}: exceeds input size limit")
    return data.decode("utf-8")


def _kind(path: Path) -> str:
    if path.name in ("pyproject.toml", "uv.lock"):
        return path.name
    if path.name.startswith("requirements") and path.suffix in (".txt", ".in"):
        return "requirements"
    raise ValueError(f"unsupported dependency file: {path}")


def _select(root: Path, paths: Sequence[Path]) -> list[Path]:
    assert isinstance(root, Path)
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    if paths:
        selected = {root / path for path in paths}
    else:
        entries = list(islice(root.iterdir(), MAX_DIRECTORY_ENTRIES + 1))
        if len(entries) > MAX_DIRECTORY_ENTRIES:
            raise ValueError("too many directory entries; select files explicitly")
        selected = {p for p in entries if p.is_file() and (
            p.name in ("pyproject.toml", "uv.lock") or
            (p.name.startswith("requirements") and p.suffix in (".txt", ".in"))
        )}
    if not 0 < len(selected) <= MAX_FILES:
        raise ValueError("expected 1 to 256 dependency files")
    for path in selected:
        _kind(path)
    return sorted(selected)


def _delay(raw: Any) -> timedelta:
    if isinstance(raw, str):
        match = re.fullmatch(r"(\d{1,5})\s*(days?|hours?|weeks?|d|h|w)", raw, re.I)
        if not match:
            match = re.fullmatch(r"P(\d{1,5})([DW])", raw, re.I)
        if match:
            count, unit = int(match[1]), match[2].lower()[0]
            delay = timedelta(days=count if unit == "d" else count * 7 if unit == "w" else 0,
                              hours=count if unit == "h" else 0)
            if delay <= timedelta(days=3650):
                return delay
    raise ValueError("unsupported uv age delay; use --min-age-days")


def _configured_delay(root: Path, override: int | None) -> timedelta:
    if override is not None:
        assert 0 <= override <= 3650
        return timedelta(days=override)
    project, config, lock = (root / name for name in ("pyproject.toml", "uv.toml", "uv.lock"))
    if config.is_file():
        uv = tomllib.loads(_read(config))
    elif project.is_file():
        uv = tomllib.loads(_read(project)).get("tool", {}).get("uv", {})
    else:
        uv = {}
    if "exclude-newer" in uv:
        return _delay(uv["exclude-newer"])
    if lock.is_file():
        span = tomllib.loads(_read(lock)).get("options", {}).get("exclude-newer-span")
        if span is not None:
            return _delay(span)
    return timedelta(days=DEFAULT_AGE_DAYS)


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _finding(path: Path, dependency: str, code: str, detail: str) -> Finding:
    return {"path": str(path), "dependency": dependency, "code": code, "detail": detail}


def _pin(raw: str) -> Pin | None:
    match = EXACT.fullmatch(raw.split(";", 1)[0].strip())
    return (_name(match[1]), match[2].lower()) if match else None


def _requirements(text: str) -> list[tuple[int, str]]:
    records: list[tuple[int, str]] = []
    pending: list[str] = []
    start = 1
    for number, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"(?:^|\s)#.*$", "", line).strip()
        if not line:
            continue
        if not pending:
            start = number
        pending.append(line.removesuffix("\\").rstrip())
        if not line.endswith("\\"):
            records.append((start, " ".join(pending)))
            pending.clear()
    if pending:
        raise ValueError("unfinished requirements continuation")
    return records


def _audit_requirements(path: Path, text: str, known: LockPins, findings: list[Finding]) -> None:
    for number, line in _requirements(text):
        location = f"line {number}"
        if line == "--require-hashes":
            continue
        if line.startswith("-"):
            findings.append(_finding(path, location, "unsupported-directive", "audit included files separately; directives are not evaluated"))
            continue
        parts = re.split(r"\s+--hash(?:=|\s+)", line)
        pin = _pin(parts[0])
        if pin is None:
            findings.append(_finding(path, location, "unpinned-version", "expected name==version"))
        if len(parts) == 1 or any(not SHA256.fullmatch(part.strip()) for part in parts[1:]):
            findings.append(_finding(path, location, "missing-hash", "expected valid SHA-256 hashes"))
        hashes = {part.strip().lower() for part in parts[1:]}
        if pin is not None and (not hashes or not hashes <= known.get(pin, set())):
            findings.append(_finding(path, location, "unknown-age", "no matching lock artifact evidence for all hashes"))


def _manifest_dependencies(data: dict[str, Any]) -> list[str]:
    project = data.get("project", {})
    groups = data.get("dependency-groups", {})
    collections = [project.get("dependencies", []), data.get("build-system", {}).get("requires", [])]
    collections.extend(project.get("optional-dependencies", {}).values())
    collections.extend(groups.values())
    dependencies: list[str] = []
    for collection in collections:
        if not isinstance(collection, list):
            raise ValueError("dependency declarations must be lists")
        for raw in collection:
            if isinstance(raw, str):
                dependencies.append(raw)
            elif not (isinstance(raw, dict) and set(raw) == {"include-group"} and raw["include-group"] in groups):
                raise ValueError("invalid dependency declaration")
    return dependencies


def _audit_manifest(path: Path, data: dict[str, Any], known: LockPins, findings: list[Finding]) -> None:
    for raw in _manifest_dependencies(data):
        pin = _pin(raw)
        name = re.match(NAME, raw.strip())
        label = name[0] if name else "dependency"
        if pin is None:
            findings.append(_finding(path, label, "unpinned-version", "expected name==version"))
        elif pin not in known:
            findings.append(_finding(path, label, "missing-lock-pin", "no matching locked version and artifact evidence"))


def _artifact_findings(path: Path, label: str, artifact: Any, cutoff: datetime, findings: list[Finding]) -> None:
    if not isinstance(artifact, dict):
        raise ValueError("invalid lock artifact")
    digest = artifact.get("hash")
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        findings.append(_finding(path, label, "missing-hash", "artifact lacks a valid SHA-256 hash"))
    try:
        uploaded = _timestamp(artifact.get("upload-time"))
    except (ValueError, OverflowError):
        findings.append(_finding(path, label, "unknown-age", "artifact lacks a valid upload-time"))
    else:
        if uploaded > cutoff:
            findings.append(_finding(path, label, "too-young", f"upload {uploaded.isoformat()} is newer than {cutoff.isoformat()}"))


def _audit_lock(path: Path, data: dict[str, Any], cutoff: datetime, findings: list[Finding]) -> LockPins:
    packages = data.get("package")
    if data.get("version") != 1 or not isinstance(packages, list):
        raise ValueError("expected a uv version 1 lockfile with package entries")
    known: LockPins = {}
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("invalid lock package")
        name, version = package.get("name"), package.get("version")
        if not isinstance(name, str) or not re.fullmatch(NAME, name):
            raise ValueError("invalid lock package name")
        label = f"{name}=={version}" if isinstance(version, str) else name
        source = package.get("source", {})
        if source in ({"editable": "."}, {"virtual": "."}):
            continue
        if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
            findings.append(_finding(path, label, "unpinned-version", "lock package lacks an exact version"))
            hashes: set[str] = set()
        else:
            hashes = known.setdefault((_name(name), version.lower()), set())
        if isinstance(source, dict) and set(source) == {"git"}:
            git = source["git"]
            if not isinstance(git, str) or not COMMIT.fullmatch(git.rpartition("#")[2]):
                findings.append(_finding(path, label, "unpinned-version", "git source lacks an immutable commit"))
            findings.append(_finding(path, label, "unknown-age", "git release age is unavailable"))
            continue
        wheels = package.get("wheels", [])
        if not isinstance(wheels, list):
            raise ValueError("lock wheels must be a list")
        artifacts = ([package["sdist"]] if "sdist" in package else []) + wheels
        if not artifacts:
            findings.append(_finding(path, label, "missing-hash", "lock package has no hashed artifacts"))
            findings.append(_finding(path, label, "unknown-age", "lock package has no upload-time evidence"))
        for artifact in artifacts:
            _artifact_findings(path, label, artifact, cutoff, findings)
            digest = artifact.get("hash")
            if isinstance(digest, str) and SHA256.fullmatch(digest):
                hashes.add(digest.lower())
    return known


def audit(root: Path, paths: Sequence[Path], age_days: int | None, as_of: datetime, strict: bool) -> dict[str, Any]:
    assert isinstance(root, Path) and as_of.tzinfo is not None
    selected = _select(root, paths)
    delay = _configured_delay(root, age_days)
    cutoff = as_of.astimezone(UTC) - delay
    findings: list[Finding] = []
    known: dict[Path, LockPins] = {}
    for path in selected:
        if _kind(path) == "uv.lock":
            known[path.parent.resolve()] = _audit_lock(path, tomllib.loads(_read(path)), cutoff, findings)
    for path in selected:
        if _kind(path) == "uv.lock":
            continue
        pins = known.get(path.parent.resolve(), {})
        text = _read(path)
        if _kind(path) == "pyproject.toml":
            _audit_manifest(path, tomllib.loads(text), pins, findings)
        else:
            _audit_requirements(path, text, pins, findings)
    findings.sort(key=lambda row: (row["path"], row["dependency"], row["code"], row["detail"]))
    unknown = sum(row["code"] == "unknown-age" for row in findings)
    violations = len(findings) - unknown
    return {
        "schema": 1, "ok": not violations and (not strict or not unknown),
        "as_of": as_of.astimezone(UTC).isoformat(), "cutoff": cutoff.isoformat(),
        "age_delay_seconds": int(delay.total_seconds()), "strict": strict,
        "files": [str(path) for path in selected], "violations": violations,
        "unknown_age": unknown, "findings": findings,
    }


def _text(report: dict[str, Any]) -> str:
    lines = [f"Dependency pin audit: {'PASS' if report['ok'] else 'FAIL'}",
             f"Files: {len(report['files'])}; violations: {report['violations']}; unknown age: {report['unknown_age']}",
             f"Release cutoff: {report['cutoff']}"]
    for row in report["findings"]:
        lines.append(f"{row['path']}: {row['dependency']}: {row['code']}: {row['detail']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = audit(args.root, args.paths, args.min_age_days, args.as_of or datetime.now(UTC), args.strict)
        rendered = canon(report) if args.json else _text(report)
        if args.out is None:
            print(rendered)
        else:
            if args.out.resolve() in {Path(path).resolve() for path in report["files"]}:
                raise ValueError("output must not overwrite a dependency file")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        parser.error(str(exc))
    return int(not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_fixture(root: Path) -> tuple[Path, Path, str, str]:
    manifest = root / "pyproject.toml"
    lock = root / "uv.lock"
    project = '[project]\ndependencies = ["Example_pkg[extra]==1.2.3; python_version >= \'3.12\'"]\n[tool.uv]\nexclude-newer = "7 days"\n'
    digest = "sha256:" + "a" * 64
    locked = (f'version = 1\n[[package]]\nname = "example-pkg"\nversion = "1.2.3"\n'
              f'source = {{ registry = "https://example.invalid" }}\n'
              f'sdist = {{ hash = "{digest}", upload-time = "2026-01-01T00:00:00Z" }}\n')
    manifest.write_text(project, encoding="utf-8")
    lock.write_text(locked, encoding="utf-8")
    return manifest, lock, project, locked


def _dst_faults(root: Path, argv: tuple[str, ...]) -> None:
    manifest, lock, project, locked = _dst_fixture(root)
    code, output, errors = _capture(argv)
    assert code == 0 and not errors and json.loads(output)["ok"]
    faults = (
        (manifest, project.replace("==1.2.3", ">=1.2.3"), "unpinned-version"),
        (manifest, project.replace("==1.2.3", "==1.2.*"), "unpinned-version"),
        (manifest, project.replace("==1.2.3", "==2.0"), "missing-lock-pin"),
        (lock, locked.replace("a" * 64, "b" * 63), "missing-hash"),
        (lock, locked.replace("2026-01-01", "2026-01-02"), "too-young"),
        (lock, locked.replace("upload-time", "other-time"), "unknown-age"),
        (lock, locked.replace('version = "1.2.3"', 'version = "*"'), "unpinned-version"),
    )
    for path, mutated, expected in faults:
        original = path.read_text(encoding="utf-8")
        path.write_text(mutated, encoding="utf-8")
        code, output, errors = _capture(argv)
        report = json.loads(output)
        assert code == 1 and not errors and not report["ok"]
        assert expected in {row["code"] for row in report["findings"]}
        assert _capture(argv) == (code, output, errors)
        path.write_text(original, encoding="utf-8")
    lock.write_text(locked.replace("upload-time", "other-time"), encoding="utf-8")
    code, output, _ = _capture(tuple(arg for arg in argv if arg != "--strict"))
    assert code == 0 and json.loads(output)["unknown_age"] == 1
    lock.write_text(locked, encoding="utf-8")


def _dst_cli(root: Path, argv: tuple[str, ...]) -> None:
    target = root / "reports" / "audit.json"
    code, output, errors = _capture((*argv, "--out", str(target)))
    assert code == 0 and not output and not errors
    assert target.read_text(encoding="utf-8") == _capture(argv)[1]
    code, output, errors = _capture((*argv, "--min-age-days", "8"))
    assert code == 1 and not errors and json.loads(output)["violations"] == 1
    code, output, errors = _capture(tuple(arg for arg in argv if arg != "--json"))
    assert code == 0 and "PASS" in output and not errors
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--min-age-days" in output and not errors
    for extra in (("--min-age-days", "-1"), ("--as-of", "yesterday"), ("missing.txt",)):
        code, output, errors = _capture((*argv, *extra))
        assert code == 2 and not output and "error:" in errors


def _dst_requirements(root: Path, argv: tuple[str, ...]) -> None:
    path = root / "requirements.txt"
    good = "Example_pkg==1.2.3 \\\n    --hash=sha256:" + "a" * 64 + "\n"
    path.write_text(good, encoding="utf-8")
    assert _capture(argv)[0] == 0
    path.write_text(good.replace("a" * 64, "b" * 64), encoding="utf-8")
    code, output, errors = _capture(argv)
    assert code == 1 and not errors and json.loads(output)["unknown_age"] == 1
    path.write_text(good + "unpinned>=2\n", encoding="utf-8")
    code, output, errors = _capture(argv)
    assert code == 1 and not errors
    assert {row["code"] for row in json.loads(output)["findings"]} == {"unpinned-version", "missing-hash"}
    path.write_text(good, encoding="utf-8")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    argv = ("--root", str(root), "--as-of", "2026-01-08T00:00:00Z", "--strict", "--json")
    _dst_faults(root, argv)
    _dst_cli(root, argv)
    _dst_requirements(root, argv)


if __name__ == "__main__":
    raise SystemExit(main())
