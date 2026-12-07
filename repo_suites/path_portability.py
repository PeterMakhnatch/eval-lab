from __future__ import annotations

import argparse
import json
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest import mock

MAX_SOURCES = 32
MAX_ENTRIES = 20_000
MAX_BYTES = 8 << 20
MAX_PATH_BYTES = 16_384
MAX_COMPONENTS = 256


@dataclass(frozen=True, slots=True)
class _Entry:
    path: str
    mode: int | None
    kind: str


def _relative_name(path: object) -> str:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError(f"expected a nonempty relative path, got {ascii(path)}")
    if len(path.encode("utf-8", "surrogateescape")) > MAX_PATH_BYTES:
        raise ValueError(f"path exceeds {MAX_PATH_BYTES} bytes")
    if path.count("/") >= MAX_COMPONENTS:
        raise ValueError(f"path exceeds {MAX_COMPONENTS} components: {ascii(path)}")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError(f"expected a relative path without empty or dot components: {ascii(path)}")
    return path


def _mode(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"(?:0o)?[0-7]{1,4}", value):
        return int(value, 8)
    if type(value) is int and 0 <= value <= 0o7777:
        return value
    raise ValueError("mode must be an octal string or an integer from 0 through 4095")


def _inventory_entry(raw: object) -> _Entry:
    if isinstance(raw, str):
        return _Entry(_relative_name(raw), None, "file")
    if not isinstance(raw, dict) or raw.keys() - {"path", "mode", "kind"}:
        raise ValueError("expected a path string or an object with path, optional mode and kind")
    path = _relative_name(raw.get("path"))
    kind = raw.get("kind", "file")
    if kind not in ("file", "dir", "symlink"):
        raise ValueError(f"invalid kind for {ascii(path)}")
    return _Entry(path, _mode(raw["mode"]) if "mode" in raw else None, kind)


def _read_inventory(source: Path) -> list[_Entry]:
    with source.open("rb") as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError(f"inventory exceeds {MAX_BYTES} bytes")
    text = raw.decode("utf-8")
    if source.suffix.lower() == ".json":
        try:
            rows = json.loads(text)
        except RecursionError as exc:
            raise ValueError("inventory JSON is too deeply nested") from exc
        if not isinstance(rows, list) or len(rows) > MAX_ENTRIES:
            raise ValueError(f"expected a JSON array of at most {MAX_ENTRIES} entries")
        return [_inventory_entry(row) for row in rows]
    if text.count("\n") + int(bool(text) and not text.endswith("\n")) > MAX_ENTRIES:
        raise ValueError(f"inventory exceeds {MAX_ENTRIES} entries")
    return [_inventory_entry(line.removesuffix("\r\n").removesuffix("\n")) for line in StringIO(text)]


def _walk(source: Path) -> list[_Entry]:
    pending = [""]
    entries: list[_Entry] = []
    total_bytes = 0
    for _ in range(MAX_ENTRIES + 1):
        if not pending:
            break
        prefix = pending.pop()
        with os.scandir(source / prefix) as children:
            for child in children:
                if len(entries) >= MAX_ENTRIES:
                    raise ValueError(f"directory exceeds {MAX_ENTRIES} entries")
                path = _relative_name(prefix + child.name)
                total_bytes += len(os.fsencode(path))
                if total_bytes > MAX_BYTES:
                    raise ValueError(f"directory inventory exceeds {MAX_BYTES} path bytes")
                mode = child.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    kind = "dir"
                    pending.append(path + "/")
                elif stat.S_ISLNK(mode):
                    kind = "symlink"
                else:
                    kind = "file" if stat.S_ISREG(mode) else "special"
                entries.append(_Entry(path, stat.S_IMODE(mode), kind))
    assert not pending and len(entries) <= MAX_ENTRIES
    return entries


_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$",
})


def _collision_key(name: str) -> str:
    normalized = unicodedata.normalize("NFC", name)
    return unicodedata.normalize("NFC", normalized.casefold())


def _reserved_name(name: str) -> bool:
    if any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name):
        return True
    stem = name.split(".", 1)[0].rstrip(" ").upper()
    if stem in _WINDOWS_RESERVED:
        return True
    return (
        len(stem) == 4
        and stem[:3] in {"COM", "LPT"}
        and stem[3] in "123456789¹²³"
    )


@dataclass(slots=True)
class _Prefix:
    index: int
    spelling: str
    variants: set[str] | None = None


def _prefix_index(entries: Sequence[_Entry]) -> dict[tuple[int, str], _Prefix]:
    prefixes: dict[tuple[int, str], _Prefix] = {}
    for entry in entries:
        parent = 0
        for part in entry.path.split("/"):
            key = (parent, _collision_key(part))
            node = prefixes.get(key)
            if node is None:
                if len(prefixes) >= 100_000:
                    raise ValueError("inventory exceeds 100000 distinct path prefixes")
                node = prefixes[key] = _Prefix(len(prefixes) + 1, part)
            elif part != node.spelling:
                if node.variants is None:
                    node.variants = {node.spelling}
                node.variants.add(part)
            parent = node.index
    return prefixes


def _collisions(prefixes: dict[tuple[int, str], _Prefix]) -> dict[tuple[int, str], tuple[str, ...]]:
    collisions = {}
    for node in prefixes.values():
        if node.variants is None:
            continue
        forms = Counter(unicodedata.normalize("NFC", part) for part in node.variants)
        needs_normalization = any(part.casefold() != node.spelling.casefold() for part in node.variants)
        for part in node.variants:
            reasons = []
            if len(forms) > 1:
                reasons.append("case-collision")
            if needs_normalization or forms[unicodedata.normalize("NFC", part)] > 1:
                reasons.append("unicode-collision")
            assert reasons
            collisions[node.index, part] = tuple(reasons)
    return collisions


def _scan(entries: Sequence[_Entry], allowed: frozenset[str]) -> list[dict[str, Any]]:
    assert len(entries) <= MAX_ENTRIES
    prefixes = _prefix_index(entries)
    collisions = _collisions(prefixes)
    by_path: dict[str, set[str]] = {}
    for entry in entries:
        found: set[str] = set()
        parts = entry.path.split("/")
        if collisions:
            parent = 0
            for part in parts:
                parent = prefixes[parent, _collision_key(part)].index
                found.update(collisions.get((parent, part), ()))
        raw = entry.path.encode("utf-8", "surrogateescape")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            found.add("non-utf8")
        if len(raw) >= 1024:
            found.add("overlong-path")
        if any(len(part) > 255 for part in raw.split(b"/")):
            found.add("overlong-name")
        if any(part.endswith((".", " ")) for part in parts):
            found.add("trailing-dot-space")
        if any(_reserved_name(part) for part in parts):
            found.add("reserved-name")
        if entry.kind != "symlink" and entry.mode is not None and entry.mode & 0o002:
            found.add("world-writable")
        if (
            entry.kind == "file"
            and entry.mode is not None
            and entry.mode & 0o111
            and entry.path not in allowed
        ):
            found.add("unexpected-executable")
        if found:
            by_path.setdefault(entry.path, set()).update(found)

    return [
        {"path": path, "reasons": sorted(by_path[path])}
        for path in sorted(by_path)
    ]


def _source_report(source: Path, allowed: frozenset[str]) -> dict[str, Any]:
    mode = source.lstat().st_mode
    if stat.S_ISDIR(mode):
        entries = _walk(source)
    elif stat.S_ISREG(mode):
        entries = _read_inventory(source)
    else:
        raise ValueError(f"not a directory or regular inventory file: {source}")
    return {
        "source": str(source),
        "paths_checked": len(entries),
        "modes_checked": sum(entry.mode is not None and entry.kind != "symlink" for entry in entries),
        "findings": _scan(entries, allowed),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.path_portability",
        description="Find artifact and workdir paths that do not travel safely between hosts.",
        epilog=("Each source is a separate namespace. Compare sibling names with Unicode canonical "
                "normalization and case folding, as a model of default macOS versus case-sensitive Linux. "
                "Also flag Windows-reserved names, trailing dots/spaces, components over 255 UTF-8 bytes "
                "and relative paths of 1024 bytes or more. List entries without a mode get name checks only."),
    )
    parser.add_argument("sources", nargs="+", type=Path, metavar="SOURCE", help=(
        "quiescent directory (no symlink traversal), UTF-8 list (one relative POSIX path per line), "
        "or .json array of paths or objects, e.g. {\"path\":\"bin/tool\",\"mode\":\"0755\",\"kind\":\"file\"}; "
        "mode and kind are optional; kind is file, dir or symlink"))
    parser.add_argument("--allow-exec", action="append", default=[], metavar="RELPATH",
                        help="allow executable bits on this exact relative file path in each source; repeatable")
    parser.add_argument("--json", action="store_true", help="emit a deterministic JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any path has findings")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _render(report: dict[str, Any], as_json: bool) -> str:
    if as_json:
        return json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    lines = ["Path portability: " + ("PASS" if report["ok"] else "FAIL")]
    for row in report["sources"]:
        lines.append(f"{json.dumps(row['source'])}: {row['paths_checked']} paths, {row['modes_checked']} modes checked")
        lines.extend(f"  {json.dumps(item['path'])}: {', '.join(item['reasons'])}" for item in row["findings"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if len(args.sources) > MAX_SOURCES or len(args.allow_exec) > MAX_ENTRIES:
            raise ValueError("too many sources or executable allowances")
        allowed = frozenset(_relative_name(path) for path in args.allow_exec)
        sources = [_source_report(path, allowed) for path in args.sources]
        ok = not any(source["findings"] for source in sources)
        text = _render({"schema": 1, "ok": ok, "sources": sources}, args.json)
        if args.out is not None:
            if args.out.exists() and any(args.out.samefile(source) for source in args.sources):
                raise ValueError("output must differ from each input source")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
        return int(args.strict and not ok)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _dst_call(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main(argv)
        except SystemExit as exc:
            status = exc.code
    assert type(status) is int
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_json(argv: list[str], expected: int) -> tuple[dict[str, Any], str]:
    status, output, errors = _dst_call([*argv, "--json"])
    assert status == expected and errors == ""
    return json.loads(output), output


def _dst_usage(argv: list[str]) -> None:
    status, output, errors = _dst_call(argv)
    assert status == 2 and output == "" and "error:" in errors
    assert "Traceback" not in errors


def _dst_one(report: dict[str, Any]) -> dict[str, list[str]]:
    assert report["schema"] == 1 and type(report["ok"]) is bool
    assert len(report["sources"]) == 1
    source = report["sources"][0]
    rows = source["findings"]
    assert [row["path"] for row in rows] == sorted({row["path"] for row in rows})
    for row in rows:
        assert row["reasons"] == sorted(set(row["reasons"]))
    return {row["path"]: row["reasons"] for row in rows}


def _dst_inventory(base: Path) -> None:
    deep = "/".join(["d" * 250] * 17)
    multi = "é" * 128
    entries = [
        "Case/alpha", "case/beta", "caf\u00e9/alpha", "cafe\u0301/beta",
        "dir/CON.txt", "trailing.", "long/" + "n" * 256, deep,
        multi, multi[:-1] + "x", "safe/COM0", "safe/NULx.log", "safe/trailing.x",
        "mixed/CAFÉ", "mixed/cafe\u0301", "parent/Z/é", "parent/z/e\u0301",
        {"path": "tool", "mode": "0755"},
        {"path": "allowed", "mode": 0o755},
        {"path": "public", "mode": 0o663},
        {"path": "folder", "mode": "0755", "kind": "dir"},
        {"path": "shared-dir", "mode": "0777", "kind": "dir"},
    ]
    source = base / "inventory.json"
    source.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    argv = [str(source), "--allow-exec", "allowed", "--strict"]
    report, rendered = _dst_json(argv, 1)
    findings = _dst_one(report)
    assert not report["ok"] and report["sources"][0]["paths_checked"] == len(entries)
    expected = {
        "Case/alpha": ["case-collision"], "case/beta": ["case-collision"],
        "caf\u00e9/alpha": ["unicode-collision"], "cafe\u0301/beta": ["unicode-collision"],
        "dir/CON.txt": ["reserved-name"], "trailing.": ["trailing-dot-space"],
        "long/" + "n" * 256: ["overlong-name"], deep: ["overlong-path"],
        multi: ["overlong-name"], "shared-dir": ["world-writable"],
        "mixed/CAFÉ": ["case-collision", "unicode-collision"],
        "mixed/cafe\u0301": ["case-collision", "unicode-collision"],
        "parent/Z/é": ["case-collision", "unicode-collision"],
        "parent/z/e\u0301": ["case-collision", "unicode-collision"],
        "tool": ["unexpected-executable"], "public": ["unexpected-executable", "world-writable"],
    }
    assert findings == expected
    Random(8173).shuffle(entries)
    source.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    permuted, permuted_rendered = _dst_json(argv, 1)
    assert permuted == report and permuted_rendered == rendered
    target = base / "nested" / "report.json"
    status, output, errors = _dst_call([
        str(source), "--allow-exec", "allowed", "--json", "--out", str(target),
    ])
    assert status == 0 and errors == "" and output == rendered
    assert target.read_bytes() == output.encode("utf-8")


def _dst_sources(base: Path) -> Path:
    left, right = base / "left.txt", base / "right.txt"
    left.write_text("Shared\n", encoding="utf-8")
    right.write_text("shared\n", encoding="utf-8")
    report, _ = _dst_json([str(left), str(right), "--strict"], 0)
    assert report["ok"] and [row["source"] for row in report["sources"]] == [str(left), str(right)]
    assert [row["paths_checked"] for row in report["sources"]] == [1, 1]
    assert all(row["findings"] == [] for row in report["sources"])
    trailing = base / "trailing.txt"
    trailing.write_text("clean\ntrail \n", encoding="utf-8")
    report, _ = _dst_json([str(trailing), "--strict"], 1)
    assert _dst_one(report) == {"trail ": ["trailing-dot-space"]}
    assert report["sources"][0]["modes_checked"] == 0
    status, output, errors = _dst_call([str(trailing)])
    assert status == 0 and '"trail ": trailing-dot-space' in output and errors == ""
    return left


def _dst_directory(base: Path) -> None:
    scan, target = base / "disk", base / "symlink-target"
    scan.mkdir()
    target.mkdir()
    (target / "CON").write_text("not visited", encoding="utf-8")
    (scan / "link").symlink_to(target, target_is_directory=True)
    (scan / "folder").mkdir()
    (scan / "folder").chmod(0o755)
    for name, mode in (("run", 0o755), ("other", 0o755), ("public", 0o666)):
        path = scan / name
        path.write_text(name, encoding="utf-8")
        path.chmod(mode)
    report, _ = _dst_json([str(scan), "--allow-exec", "run", "--strict"], 1)
    assert _dst_one(report) == {
        "other": ["unexpected-executable"], "public": ["world-writable"],
    }
    with mock.patch("os.scandir", side_effect=PermissionError("injected scandir")):
        _dst_usage([str(scan), "--json"])


def _dst_bad_inputs(base: Path, clean: Path) -> None:
    _dst_usage([])
    _dst_usage([str(base / "absent")])
    _dst_usage([str(clean), "--out", str(clean)])
    assert clean.read_bytes() == b"Shared\n"
    invalid_utf8 = base / "invalid-utf8.txt"
    invalid_utf8.write_bytes(b"clean\n\xff\n")
    _dst_usage([str(invalid_utf8)])
    payloads = [
        "{", "{}", "[1]", "[{\"path\": 1}]",
        "[{\"path\": \"x\", \"kind\": \"socket\"}]",
        "[{\"path\": \"x\", \"mode\": \"09\"}]",
    ]
    for index, payload in enumerate(payloads):
        source = base / f"bad-{index}.json"
        source.write_text(payload, encoding="utf-8")
        _dst_usage([str(source)])
    for index, value in enumerate(["", "/absolute", "a//b", "./a", "a/./b", "a/../b", "a\0b"]):
        source = base / f"bad-path-{index}.json"
        source.write_text(json.dumps([value]), encoding="utf-8")
        _dst_usage([str(source)])
    output_directory = base / "output-directory"
    output_directory.mkdir()
    _dst_usage([str(clean), "--json", "--out", str(output_directory)])


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        status, output, errors = _dst_call(["--help"])
        assert status == 0 and "--allow-exec" in output and "--strict" in output and errors == ""
        clean = _dst_sources(base)
        _dst_inventory(base)
        _dst_directory(base)
        _dst_bad_inputs(base, clean)


if __name__ == "__main__":
    raise SystemExit(main())
