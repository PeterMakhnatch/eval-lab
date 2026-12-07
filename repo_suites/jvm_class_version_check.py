from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
BASE_VERSION = 8
MIN_MAJOR = 45
PREVIEW_FLOOR = 56
PREVIEW_MINOR = 65535
MAX_FEATURE = 80
MAX_ENTRIES = 100_000
MAX_ARCHIVES = 4_096
MAX_FINDINGS = 10_000
MAX_MANIFEST = 1 << 20
MAX_WALK = 100_000
MAX_DEPTH = 32
MAX_NAME = 8_192
HEADER_BYTES = 8
_MANIFEST = "META-INF/MANIFEST.MF"
_VERSION_PREFIX = "META-INF/versions/"
_TOKEN = b"MULTI-RELEASE: TRUE"
_MAGIC = b"\xca\xfe\xba\xbe"
_ARCHIVE_SUFFIXES = (".jar", ".zip", ".war", ".ear")
_REASONS = frozenset(("too_new", "too_old", "preview", "bad_minor", "bad_magic", "truncated"))
_MR_TRUE = b"Manifest-Version: 1.0\r\nMulti-Release: true\r\n\r\n"
_MR_FALSE = b"Manifest-Version: 1.0\r\nMulti-Release: false\r\n\r\n"
_MR_UPPER = b"Manifest-Version: 1.0\r\nMulti-Release: TRUE\r\n\r\n"
_MR_SECTION = b"Manifest-Version: 1.0\r\n\r\nName: com/Foo.class\r\nMulti-Release: true\r\n\r\n"
_FOO = "com/Foo.class"
_V8 = "META-INF/versions/8/com/Foo.class"
_V11 = "META-INF/versions/11/com/Foo.class"
_V17 = "META-INF/versions/17/com/Foo.class"
_V21 = "META-INF/versions/21/com/Foo.class"
_V09 = "META-INF/versions/09/com/Foo.class"
_VCASE = "META-INF/VERSIONS/17/com/Foo.class"


def _jvm_feature(raw: str) -> int:
    parts = raw.split(".")
    if not 1 <= len(parts) <= 4 or any(
        not part.isascii() or not part.isdigit() or (len(part) > 1 and part.startswith("0"))
        for part in parts
    ):
        raise argparse.ArgumentTypeError("jvm must be a feature version such as 17 or 1.8")
    feature = int(parts[1]) if parts[0] == "1" and len(parts) >= 2 else int(parts[0])
    if not 8 <= feature <= MAX_FEATURE:
        raise argparse.ArgumentTypeError(f"jvm feature must be between 8 and {MAX_FEATURE}")
    return feature


def _bounded(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit() or raw.startswith("0") or int(raw) > MAX_ENTRIES:
        raise argparse.ArgumentTypeError(f"max entries must be from 1 to {MAX_ENTRIES}")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.jvm_class_version_check",
        description="Identify JAR classes too new for the verifier JVM, using the multi-release class it selects.",
    )
    parser.add_argument("path", type=Path, help="JAR, class file, or directory")
    parser.add_argument("--jvm", type=_jvm_feature, required=True, help="verifier feature version")
    parser.add_argument("--enable-preview", action="store_true")
    parser.add_argument("--max-entries", type=_bounded, default=MAX_ENTRIES)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a selected class is unloadable")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _versioned_name(name: str) -> tuple[int, str] | None:
    if not name.startswith(_VERSION_PREFIX) or name.endswith("/"):
        return None
    rest = name[len(_VERSION_PREFIX):]
    slash = rest.find("/")
    token = rest[:slash] if slash > 0 else ""
    if (
        slash <= 0
        or not token.isascii()
        or not token.isdigit()
        or token.startswith("0")
        or len(token) > 10
    ):
        return None
    version = int(token)
    basename = rest[slash + 1:]
    if version <= 0 or version > 2_147_483_647 or not basename or basename.endswith("/"):
        return None
    return version, basename


def _candidate_class(name: str) -> str | None:
    if not name.endswith(".class") or name.endswith("/") or len(name) > MAX_NAME:
        return None
    versioned = _versioned_name(name)
    if versioned is not None:
        base = versioned[1]
        return base if base.endswith(".class") and not base.startswith("META-INF/") else None
    return None if name.startswith("META-INF/") else name


def _choose(class_name: str, names: set[str], multi: bool, feature: int) -> str | None:
    assert 8 <= feature <= MAX_FEATURE and class_name
    if multi and feature > BASE_VERSION and not class_name.startswith("META-INF"):
        version = feature
        for _ in range(feature - BASE_VERSION + 1):
            candidate = f"{_VERSION_PREFIX}{version}/{class_name}"
            if candidate in names:
                return candidate
            version -= 1
        assert version == BASE_VERSION - 1
    return class_name if class_name in names else None


def _select(names: set[str], multi: bool, feature: int) -> dict[str, str]:
    assert len(names) <= MAX_ENTRIES
    selected: dict[str, str] = {}
    logical = {candidate for name in names if (candidate := _candidate_class(name)) is not None}
    for class_name in logical:
        chosen = _choose(class_name, names, multi, feature)
        if chosen is not None:
            selected[class_name] = chosen
    assert len(selected) <= len(names)
    return selected


def _classify(header: bytes, max_major: int, preview: bool) -> tuple[str | None, int | None, int | None]:
    assert MIN_MAJOR <= max_major <= MAX_FEATURE + 44
    if len(header) < HEADER_BYTES:
        return "truncated", None, None
    if header[:4] != _MAGIC:
        return "bad_magic", None, None
    minor = int.from_bytes(header[4:6], "big")
    major = int.from_bytes(header[6:8], "big")
    if major < MIN_MAJOR:
        return "too_old", major, minor
    if major > max_major:
        return "too_new", major, minor
    if major < PREVIEW_FLOOR or minor == 0:
        return None, major, minor
    if minor != PREVIEW_MINOR:
        return "bad_minor", major, minor
    if preview and major == max_major:
        return None, major, minor
    return "preview", major, minor


def _main_value(data: bytes, key: str) -> str | None:
    logical: list[str] = []
    for line in data.decode("utf-8", "replace").splitlines()[:10_000]:
        if line.startswith(" ") and logical:
            logical[-1] += line[1:]
            continue
        if line == "":
            break
        logical.append(line)
    for line in logical:
        name, sep, value = line.partition(":")
        if sep and " " not in name and name.lower() == key:
            return value[1:] if value.startswith(" ") else value
    return None


def _is_multi_release(data: bytes) -> bool:
    assert len(data) <= MAX_MANIFEST
    folded = bytes(value - 32 if 97 <= value <= 122 else value for value in data)
    if _TOKEN not in folded:
        return False
    value = _main_value(data, "multi-release")
    return value is not None and value.lower() == "true"


def _manifest_name(names: Sequence[str]) -> str | None:
    found: str | None = None
    for name in names:
        if len(name) == len(_MANIFEST) and name.lower() == _MANIFEST.lower():
            found = name
    return found


def _read_capped(source: Any, limit: int) -> bytes:
    assert 0 < limit <= MAX_MANIFEST
    chunks: list[bytes] = []
    total = 0
    for _ in range(limit + 1):
        want = min(8192, limit - total + 1)
        block = source.read(want)
        if not isinstance(block, bytes) or len(block) > want:
            raise ValueError("read returned an invalid block")
        if not block:
            return b"".join(chunks)
        total += len(block)
        if total > limit:
            raise ValueError("manifest exceeds size limit")
        chunks.append(block)
    raise ValueError("manifest exceeds size limit")


def _read_header(source: Any) -> bytes:
    block = source.read(HEADER_BYTES)
    if not isinstance(block, bytes) or len(block) > HEADER_BYTES:
        raise ValueError("class header read returned an invalid block")
    return block


def _evaluate(
    label: str,
    names: Sequence[str],
    read: Callable[[str], bytes],
    manifest: bytes | None,
    feature: int,
    preview: bool,
) -> dict[str, Any]:
    assert label and 8 <= feature <= MAX_FEATURE and len(names) <= MAX_ENTRIES
    selected = _select(set(names), bool(manifest) and _is_multi_release(manifest), feature)
    findings: list[dict[str, Any]] = []
    chosen: list[dict[str, Any]] = []
    for class_name in sorted(selected):
        entry = selected[class_name]
        reason, major, minor = _classify(read(entry), feature + 44, preview)
        parsed = None if entry == class_name else _versioned_name(entry)
        if parsed is not None:
            assert parsed[1] == class_name
        row = {
            "class": class_name,
            "entry": entry,
            "version": 0 if parsed is None else parsed[0],
            "major": major,
            "minor": minor,
        }
        chosen.append(row)
        if reason is None:
            continue
        assert reason in _REASONS
        findings.append({"jar": label, **row, "reason": reason})
        if len(findings) > MAX_FINDINGS:
            raise ValueError(f"findings exceed {MAX_FINDINGS}")
    chosen_names = set(selected.values())
    ignored = sum(
        1 for name in dict.fromkeys(names)
        if _candidate_class(name) is not None and name not in chosen_names
    )
    assert len(chosen) == len(selected) and ignored <= len(names)
    return {"class_count": len(chosen), "ignored_count": ignored, "findings": findings, "selected": chosen}


def _scan_zip(path: Path, label: str, feature: int, preview: bool, max_entries: int) -> dict[str, Any]:
    assert isinstance(path, Path) and label
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > max_entries:
            raise ValueError(f"{label} exceeds {max_entries} entries")
        names = [info.filename for info in infos]
        indexed = {info.filename: info for info in infos}
        manifest_info = indexed.get(_manifest_name(names) or "")
        manifest = None
        if manifest_info is not None:
            with archive.open(manifest_info) as source:
                manifest = _read_capped(source, MAX_MANIFEST)

        def read(name: str) -> bytes:
            try:
                with archive.open(indexed[name]) as source:
                    return _read_header(source)
            except RuntimeError as exc:
                raise ValueError(f"cannot read {name}: {exc}") from exc

        return _evaluate(label, names, read, manifest, feature, preview)


def _walk(root: Path) -> list[tuple[str, Path]]:
    pending: list[tuple[Path, int]] = [(root, 0)]
    files: list[tuple[str, Path]] = []
    seen = 0
    while pending:
        assert len(pending) <= MAX_WALK
        current, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise ValueError("directory exceeds depth limit")
        with os.scandir(current) as scan:
            for entry in scan:
                seen += 1
                if seen > MAX_WALK:
                    raise ValueError(f"directory exceeds {MAX_WALK} entries")
                if entry.is_symlink():
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append((path, depth + 1))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                rel = path.relative_to(root).as_posix()
                if not rel or len(rel) > MAX_NAME or "\x00" in rel:
                    raise ValueError("entry name exceeds limit")
                files.append((rel, path))
    assert len(files) <= seen <= MAX_WALK
    return files


def _scan_exploded(
    label: str,
    files: Sequence[tuple[str, Path]],
    feature: int,
    preview: bool,
    max_entries: int,
) -> dict[str, Any]:
    if len(files) > max_entries:
        raise ValueError(f"{label} exceeds {max_entries} entries")
    names = [name for name, _path in files]
    indexed = {name: path for name, path in files}
    manifest_path = indexed.get(_manifest_name(names) or "")
    manifest = None
    if manifest_path is not None:
        with manifest_path.open("rb") as source:
            manifest = _read_capped(source, MAX_MANIFEST)

    def read(name: str) -> bytes:
        with indexed[name].open("rb") as source:
            return _read_header(source)

    return _evaluate(label, names, read, manifest, feature, preview)


def _collect(path: Path, feature: int, preview: bool, max_entries: int) -> list[dict[str, Any]]:
    if path.is_file():
        if path.suffix.lower() != ".class":
            return [_scan_zip(path, path.name, feature, preview, max_entries)]
        with path.open("rb") as source:
            header = _read_header(source)
        return [_evaluate(path.name, [path.name], lambda _name: header, None, feature, preview)]
    if not path.is_dir():
        raise ValueError(f"not a file or directory: {path}")
    archives: list[tuple[str, Path]] = []
    exploded: list[tuple[str, Path]] = []
    for name, child in _walk(path):
        if name.lower().endswith(_ARCHIVE_SUFFIXES):
            archives.append((name, child))
        else:
            exploded.append((name, child))
    if len(archives) > MAX_ARCHIVES:
        raise ValueError(f"directory exceeds {MAX_ARCHIVES} archives")
    parts: list[dict[str, Any]] = []
    if any(name.endswith(".class") for name, _child in exploded[:MAX_WALK]):
        parts.append(_scan_exploded(path.name, exploded, feature, preview, max_entries))
    for name, archive in archives:
        parts.append(_scan_zip(archive, name, feature, preview, max_entries))
    assert len(parts) <= MAX_ARCHIVES
    return parts


def build_report(
    path: Path,
    *,
    jvm: int,
    enable_preview: bool = False,
    max_entries: int = MAX_ENTRIES,
) -> dict[str, Any]:
    assert isinstance(path, Path)
    if type(jvm) is not int or not 8 <= jvm <= MAX_FEATURE:
        raise ValueError(f"jvm feature must be between 8 and {MAX_FEATURE}")
    if type(max_entries) is not int or not 0 < max_entries <= MAX_ENTRIES:
        raise ValueError(f"max entries must be between 1 and {MAX_ENTRIES}")
    if not path.exists():
        raise FileNotFoundError(path)
    parts = _collect(path, jvm, enable_preview, max_entries)
    findings: list[dict[str, Any]] = []
    class_count = 0
    ignored_count = 0
    for part in parts:
        class_count += part["class_count"]
        ignored_count += part["ignored_count"]
        findings.extend(part["findings"])
        if len(findings) > MAX_FINDINGS:
            raise ValueError(f"findings exceed {MAX_FINDINGS}")
    findings.sort(key=lambda row: (row["jar"], row["class"], row["entry"], row["reason"]))
    assert class_count >= 0 and ignored_count >= 0
    return {
        "schema": SCHEMA, "root": str(path), "jvm": jvm, "max_major": jvm + 44,
        "enable_preview": enable_preview, "ok": not findings, "archive_count": len(parts),
        "class_count": class_count, "ignored_count": ignored_count,
        "finding_count": len(findings), "findings": findings,
    }


def _text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} jvm={report['jvm']} max_major={report['max_major']} "
        f"enable_preview={int(report['enable_preview'])} archive_count={report['archive_count']} "
        f"class_count={report['class_count']} ignored_count={report['ignored_count']} "
        f"finding_count={report['finding_count']} ok={int(report['ok'])}"
    ]
    for row in report["findings"]:
        major = "none" if row["major"] is None else str(row["major"])
        minor = "none" if row["minor"] is None else str(row["minor"])
        lines.append(
            f"jar={json.dumps(row['jar'])} class={json.dumps(row['class'])} "
            f"entry={json.dumps(row['entry'])} version={row['version']} "
            f"major={major} minor={minor} reason={row['reason']}"
        )
    return "\n".join(lines)


def _execute(args: argparse.Namespace) -> int:
    path, out = args.path, args.out
    assert isinstance(path, Path) and (out is None or isinstance(out, Path))
    if out is not None and out.resolve() == path.resolve():
        raise ValueError("--out must not overwrite the input")
    report = build_report(
        path, jvm=args.jvm, enable_preview=bool(args.enable_preview), max_entries=args.max_entries
    )
    text = canon(report) if args.json else _text(report)
    if out is None:
        print(text)
        return int(args.strict and not report["ok"])
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_symlink() or (out.exists() and not out.is_file()):
        raise ValueError("--out must name a regular file")
    out.write_text(text + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _class_bytes(major: int, minor: int = 0) -> bytes:
    assert 0 <= major <= 65535 and 0 <= minor <= 65535
    return _MAGIC + minor.to_bytes(2, "big") + major.to_bytes(2, "big")


def _dst_jar(path: Path, entries: Sequence[tuple[str, bytes]], manifest: bytes | None = None) -> None:
    assert 0 < len(entries) <= 8
    with zipfile.ZipFile(path, "w") as archive:
        if manifest is not None:
            archive.writestr(_MANIFEST, manifest)
        for name, data in entries:
            assert name and len(name) <= MAX_NAME and len(data) <= 64
            archive.writestr(name, data)


def _check_scan(
    root: Path, name: str, entries: Sequence[tuple[str, bytes]], manifest: bytes | None,
    jvm: int, preview: bool, entry: str | None, major: int | None, reason: str | None, ignored: int,
) -> None:
    path = root / name
    _dst_jar(path, entries, manifest)
    scan = _scan_zip(path, path.name, jvm, preview, MAX_ENTRIES)
    report = build_report(path, jvm=jvm, enable_preview=preview)
    assert report["findings"] == scan["findings"] and report["ignored_count"] == ignored
    assert report["ok"] == (not scan["findings"]) and report["max_major"] == jvm + 44
    if entry is None:
        assert scan["class_count"] == 0 and scan["findings"] == []
        return
    selected = scan["selected"]
    parsed = _versioned_name(entry)
    assert len(selected) == 1 and selected[0]["entry"] == entry and selected[0]["major"] == major
    assert selected[0]["version"] == (0 if parsed is None else parsed[0])
    if reason is None:
        assert scan["findings"] == []
        return
    assert scan["findings"][0]["reason"] == reason and scan["findings"][0]["entry"] == entry
    assert scan["findings"][0]["jar"] == name


def _dst_cases(root: Path) -> None:
    foo = _class_bytes
    hides = ((_FOO, foo(65)), (_V17, foo(61)))
    jvm8 = ((_FOO, foo(52)), (_V11, foo(65)))
    preview = ((_FOO, foo(61, PREVIEW_MINOR)),)
    _check_scan(root, "plain-ok.jar", ((_FOO, foo(52)),), None, 17, False, _FOO, 52, None, 0)
    _check_scan(root, "plain-new.jar", ((_FOO, foo(65)),), None, 17, False, _FOO, 65, "too_new", 0)
    _check_scan(root, "plain-over.jar", ((_FOO, foo(62)),), None, 17, False, _FOO, 62, "too_new", 0)
    _check_scan(root, "mr-hides.jar", hides, _MR_TRUE, 17, False, _V17, 61, None, 1)
    _check_scan(root, "mr-future.jar", ((_FOO, foo(52)), (_V21, foo(65))), _MR_TRUE, 17, False, _FOO, 52, None, 1)
    _check_scan(root, "mr-only-future.jar", ((_V21, foo(65)),), _MR_TRUE, 17, False, None, None, None, 1)
    _check_scan(root, "mr-selected-new.jar", ((_FOO, foo(52)), (_V17, foo(65))), _MR_TRUE, 17, False, _V17, 65, "too_new", 1)
    _check_scan(root, "mr-dir-ok.jar", ((_FOO, foo(52)), (_V11, foo(61))), _MR_TRUE, 17, False, _V11, 61, None, 1)
    _check_scan(root, "mr-off.jar", ((_FOO, foo(65)), (_V17, foo(52))), _MR_FALSE, 17, False, _FOO, 65, "too_new", 1)
    _check_scan(root, "mr-jvm8.jar", jvm8, _MR_TRUE, 8, False, _FOO, 52, None, 1)
    _check_scan(root, "mr-jvm17.jar", jvm8, _MR_TRUE, 17, False, _V11, 65, "too_new", 1)
    _check_scan(root, "mr-leadzero.jar", ((_FOO, foo(65)), (_V09, foo(52))), _MR_TRUE, 17, False, _FOO, 65, "too_new", 0)
    _check_scan(root, "dup.jar", ((_FOO, foo(65)), (_FOO, foo(52))), None, 17, False, _FOO, 52, None, 0)
    _check_scan(root, "mr-v8.jar", ((_FOO, foo(65)), (_V8, foo(52))), _MR_TRUE, 17, False, _V8, 52, None, 1)
    _check_scan(root, "mr-case.jar", ((_FOO, foo(65)), (_VCASE, foo(52))), _MR_TRUE, 17, False, _FOO, 65, "too_new", 0)
    _check_scan(root, "mr-upper.jar", hides, _MR_UPPER, 17, False, _V17, 61, None, 1)
    _check_scan(root, "mr-section.jar", ((_FOO, foo(65)), (_V17, foo(52))), _MR_SECTION, 17, False, _FOO, 65, "too_new", 1)
    _check_scan(root, "preview-off.jar", preview, None, 17, False, _FOO, 61, "preview", 0)
    _check_scan(root, "preview-on.jar", preview, None, 17, True, _FOO, 61, None, 0)
    _check_scan(root, "bad-minor.jar", ((_FOO, foo(61, 1)),), None, 17, False, _FOO, 61, "bad_minor", 0)
    _check_scan(root, "too-old.jar", ((_FOO, foo(44)),), None, 17, False, _FOO, 44, "too_old", 0)
    _check_scan(root, "truncated.jar", ((_FOO, _MAGIC),), None, 17, False, _FOO, None, "truncated", 0)
    _check_scan(root, "magic.jar", ((_FOO, b"notaclass"),), None, 17, False, _FOO, None, "bad_magic", 0)


def _dst_trees(root: Path) -> None:
    exploded = root / "exploded-app"
    (exploded / "META-INF" / "versions" / "17" / "com").mkdir(parents=True)
    (exploded / "META-INF" / "MANIFEST.MF").write_bytes(_MR_TRUE)
    (exploded / "com").mkdir()
    (exploded / "com" / "Foo.class").write_bytes(_class_bytes(65))
    (exploded / "META-INF" / "versions" / "17" / "com" / "Foo.class").write_bytes(_class_bytes(61))
    selected = _collect(exploded, 17, False, MAX_ENTRIES)[0]["selected"]
    assert build_report(exploded, jvm=17)["ok"] and selected[0]["entry"] == _V17 and selected[0]["major"] == 61
    libs = root / "libs"
    libs.mkdir()
    _dst_jar(libs / "ok.jar", ((_FOO, _class_bytes(52)),))
    _dst_jar(libs / "new.jar", ((_FOO, _class_bytes(65)),))
    findings = build_report(libs, jvm=17)["findings"]
    assert len(findings) == 1 and findings[0]["jar"] == "new.jar" and findings[0]["reason"] == "too_new"
    (root / "Loose.class").write_bytes(_class_bytes(65))
    assert build_report(root / "Loose.class", jvm=17)["findings"][0]["reason"] == "too_new"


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
    new, ok, preview = root / "plain-new.jar", root / "plain-ok.jar", root / "preview-on.jar"
    report = build_report(new, jvm=17)
    code, output, errors = _dst_capture((str(new), "--jvm", "17", "--json", "--strict"))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    code, output, errors = _dst_capture((str(new), "--jvm", "17"))
    assert code == 0 and errors == "" and "reason=too_new" in output and "ok=0" in output
    out = root / "nested" / "report.json"
    captured = _dst_capture((str(new), "--jvm", "17", "--json", "--strict", "--out", str(out)))
    assert captured == (1, "", "") and out.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _dst_capture((str(ok), "--jvm", "17", "--strict", "--json"))
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    code, output, errors = _dst_capture((str(preview), "--jvm", "17", "--enable-preview", "--strict"))
    assert code == 0 and errors == "" and "ok=1" in output
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--jvm", "--enable-preview"))


def _dst_faults(root: Path) -> None:
    new, hides = root / "plain-new.jar", root / "mr-hides.jar"
    (root / "invalid.jar").write_bytes(b"not a zip")
    original = new.read_bytes()
    cases = (
        (str(root / "missing.jar"), "--jvm", "17"),
        (str(root / "invalid.jar"), "--jvm", "17"),
        (str(new), "--jvm", "7"),
        (str(new), "--max-entries", "0"),
        (str(hides), "--max-entries", "1", "--jvm", "17"),
        (str(new), "--jvm", "17", "--out", str(new)),
    )
    for argv in cases:
        code, output, errors = _dst_capture(argv)
        assert code == 2 and output == "" and "error:" in errors
    assert new.read_bytes() == original
    with patch.object(zipfile.ZipFile, "open", side_effect=OSError("injected read failure")):
        code, output, errors = _dst_capture((str(new), "--jvm", "17", "--json"))
    assert code == 2 and output == "" and "injected read failure" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jvm-class-version-", dir=root) as raw:
        fixture = Path(raw)
        _dst_cases(fixture)
        _dst_trees(fixture)
        _dst_cli(fixture)
        _dst_faults(fixture)
    args = build_parser().parse_args(("app.jar", "--jvm", "17"))
    assert args.jvm == 17 and args.max_entries == MAX_ENTRIES and args.out is None
    assert not args.json and not args.strict and not args.enable_preview


if __name__ == "__main__":
    raise SystemExit(main())
