from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import random
import re
import stat
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import TypedDict

MANIFEST_NAME = ".cargo-checksum.json"
MAX_VENDOR_ENTRIES = 100_000
MAX_FILES_TOTAL = 2_000_000
MAX_MANIFEST_BYTES = 16 << 20
MAX_FILE_BYTES = 64 << 30
CHUNK_BYTES = 1 << 20
MAX_PATH_CHARS = 4096
MAX_PATH_DEPTH = 256
DIGEST = re.compile(r"[0-9a-fA-F]{64}")


class Finding(TypedDict):
    crate: str
    path: str
    reason: str


class Report(TypedDict):
    ok: bool
    crates_checked: int
    files_checked: int
    findings: list[Finding]


class EntryError(ValueError):
    pass


@contextmanager
def _open_at(parent: int, name: str, flags: int) -> Iterator[int]:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _parts(path: str) -> list[str]:
    if not path or len(path) > MAX_PATH_CHARS or "\0" in path or "\\" in path:
        raise EntryError("invalid_path")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EntryError("invalid_path") from exc
    parts = path.split("/")
    if len(parts) > MAX_PATH_DEPTH or any(part in ("", ".", "..") for part in parts):
        raise EntryError("invalid_path")
    return parts


@contextmanager
def _regular_file(crate: int, path: str, limit: int) -> Iterator[tuple[int, int]]:
    parts = _parts(path)
    with ExitStack() as opened:
        parent = crate
        for part in parts[:-1]:
            parent = opened.enter_context(_open_at(parent, part, os.O_DIRECTORY))
        fd = opened.enter_context(_open_at(parent, parts[-1], 0))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise EntryError("not_regular")
        if info.st_size > limit:
            raise EntryError("too_large")
        yield fd, info.st_size


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _manifest(crate: int) -> dict[str, object]:
    with (
        _regular_file(crate, MANIFEST_NAME, MAX_MANIFEST_BYTES) as (fd, size),
        os.fdopen(fd, "rb", closefd=False) as handle,
    ):
        data = handle.read(size + 1)
    if len(data) != size:
        raise EntryError("changed")
    try:
        manifest = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise EntryError("invalid_manifest") from exc
    if not isinstance(manifest, dict) or not isinstance(files := manifest.get("files"), dict):
        raise EntryError("invalid_manifest")
    return files


def _verify_file(crate: int, path: str, expected: object) -> None:
    if not isinstance(expected, str) or not DIGEST.fullmatch(expected):
        raise EntryError("invalid_digest")
    digest = hashlib.sha256()
    with (
        _regular_file(crate, path, MAX_FILE_BYTES) as (fd, size),
        os.fdopen(fd, "rb", closefd=False) as handle,
    ):
        for offset in range(0, size, CHUNK_BYTES):
            chunk_size = min(size - offset, CHUNK_BYTES)
            data = handle.read(chunk_size)
            if len(data) != chunk_size:
                raise EntryError("changed")
            digest.update(data)
        if handle.read(1) or digest.hexdigest() != expected.lower():
            raise EntryError("changed")


def _reason(error: OSError | EntryError) -> str:
    if isinstance(error, EntryError):
        return str(error)
    if error.errno == errno.ENOENT:
        return "missing"
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
        return "not_regular"
    return "unreadable"


def _verify_crate(vendor: int, name: str, budget: int, findings: list[Finding]) -> int:
    try:
        with _open_at(vendor, name, os.O_DIRECTORY) as crate:
            files = _manifest(crate)
            if len(files) > budget:
                raise ValueError(f"vendor scan exceeds {MAX_FILES_TOTAL} manifest entries")
            for path, expected in sorted(files.items()):
                try:
                    _verify_file(crate, path, expected)
                except (OSError, EntryError) as exc:
                    findings.append({"crate": name, "path": path, "reason": _reason(exc)})
            return len(files)
    except (OSError, EntryError) as exc:
        findings.append({"crate": name, "path": MANIFEST_NAME, "reason": _reason(exc)})
        return 0


def verify_vendor(vendor_dir: Path) -> Report:
    findings: list[Finding] = []
    files_checked = 0
    vendor = os.open(vendor_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(vendor) as entries:
            crates = []
            for i, entry in enumerate(islice(entries, MAX_VENDOR_ENTRIES + 1)):
                if i == MAX_VENDOR_ENTRIES:
                    raise ValueError(f"vendor directory exceeds {MAX_VENDOR_ENTRIES} entries")
                if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                    crates.append(entry.name)
        if not crates:
            raise ValueError(f"no vendored crate directories in {vendor_dir}")
        for name in sorted(crates):
            files_checked += _verify_crate(vendor, name, MAX_FILES_TOTAL - files_checked, findings)
    finally:
        os.close(vendor)
    assert 0 < len(crates) <= MAX_VENDOR_ENTRIES and 0 <= files_checked <= MAX_FILES_TOTAL
    return {"ok": not findings, "crates_checked": len(crates), "files_checked": files_checked, "findings": findings}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cargo_vendor_integrity",
        description="Check SHA-256 for each file listed in each vendored crate's .cargo-checksum.json.",
        epilog="Checks local files against local manifests, not package archives or Cargo.lock.",
    )
    parser.add_argument("--vendor-dir", "--vendor", type=Path, default=Path("vendor"),
                        help="Cargo vendor directory (default: vendor)")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    parser.add_argument("--strict", action="store_true", help="exit 1 for integrity findings")
    parser.add_argument("--out", type=Path, help="also write the report to a file outside the vendor directory")
    return parser


def _write_report(target: Path, vendor: Path, text: str) -> None:
    parent = target.parent.resolve()
    if (parent / target.name).is_relative_to(vendor.resolve()):
        raise ValueError("--out must be outside the vendor directory")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as scratch:
        temporary = Path(scratch) / "report"
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = verify_vendor(args.vendor_dir)
        if args.json:
            text = json.dumps(report, sort_keys=True, separators=(",", ":"))
        else:
            status = "PASS" if report["ok"] else "FAIL"
            lines = [f"{status} crates_checked={report['crates_checked']} files_checked={report['files_checked']}"]
            lines.extend(
                f"{item['reason']} crate={json.dumps(item['crate'])} path={json.dumps(item['path'])}"
                for item in report["findings"]
            )
            text = "\n".join(lines)
        text += "\n"
        if args.out is not None:
            _write_report(args.out, args.vendor_dir, text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


DST_CRATES = ("alpha", "beta-1.2.3", "gamma_core")
DST_FILES = ("Cargo.toml", "src/lib.rs", "src/deep/nested/mod.rs", "assets/blob.bin")


def _dst_call(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main(argv)
        except SystemExit as exc:
            status = exc.code
    assert type(status) is int
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_manifest(vendor: Path, crate: str, files: dict[str, bytes], extra: dict[str, str] | None = None) -> None:
    entries = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    manifest = {"files": {**entries, **(extra or {})}, "package": None if crate == "alpha" else "b" * 64}
    (vendor / crate / MANIFEST_NAME).write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")


def _dst_build(vendor: Path, rng: random.Random) -> dict[tuple[str, str], bytes]:
    contents: dict[tuple[str, str], bytes] = {}
    for crate in DST_CRATES:
        files = {name: b"\x00\xff" + rng.randbytes(48) + name.encode() for name in DST_FILES}
        for name, data in files.items():
            (vendor / crate / name).parent.mkdir(parents=True, exist_ok=True)
            (vendor / crate / name).write_bytes(data)
            contents[(crate, name)] = data
        (vendor / crate / "unmanifested.txt").write_text("not audited\n", encoding="utf-8")
        _dst_manifest(vendor, crate, files)
    return contents


def _dst_rows(report: Report) -> list[tuple[str, str, str]]:
    rows = [(row["crate"], row["path"], row["reason"]) for row in report["findings"]]
    assert rows == sorted(rows, key=lambda row: (row[0], row[1]))
    return rows


def _dst_clean(vendor: Path, contents: dict[tuple[str, str], bytes]) -> None:
    report = verify_vendor(vendor)
    assert report["ok"] is True and report["findings"] == []
    assert report["crates_checked"] == len(DST_CRATES) and report["files_checked"] == len(contents)


def _dst_faults(vendor: Path, contents: dict[tuple[str, str], bytes], seed: int) -> list[tuple[str, str, str]]:
    rng = random.Random(seed)
    expected = []
    for index, (crate, name) in enumerate(rng.sample(sorted(contents), 6)):
        path, data = vendor / crate / name, contents[(crate, name)]
        if index % 3 == 0:
            path.unlink()
        elif index % 3 == 1:
            changed = bytearray(data)
            changed[rng.randrange(len(data))] ^= 1
            path.write_bytes(changed)
        else:
            path.write_bytes(data + b"\n")
        expected.append((crate, name, "missing" if index % 3 == 0 else "changed"))
    expected.sort(key=lambda row: (row[0], row[1]))
    report = verify_vendor(vendor)
    assert report["ok"] is False and _dst_rows(report) == expected and verify_vendor(vendor) == report
    assert report["crates_checked"] == len(DST_CRATES) and report["files_checked"] == len(contents)
    return expected


def _dst_cli(base: Path, vendor: Path, expected: list[tuple[str, str, str]]) -> None:
    status, output, errors = _dst_call(["--help"])
    assert status == 0 and errors == "" and "--strict" in output
    args, report = ["--vendor-dir", str(vendor)], verify_vendor(vendor)
    assert _dst_call(["--vendor", str(vendor)])[0] == 0
    status, text, errors = _dst_call(args)
    assert status == 0 and errors == "" and not text.startswith("{")
    lines = text.splitlines()
    assert all(any(f'crate="{c}" path="{p}"' in line and r in line for line in lines) for c, p, r in expected)
    assert _dst_call([*args, "--strict"]) == (1, text, "")
    out = base / "report.json"
    status, output, errors = _dst_call([*args, "--json", "--strict", "--out", str(out)])
    assert status == 1 and errors == "" and output.endswith("\n") and output.count("\n") == 1
    assert json.loads(output) == report and out.read_text(encoding="utf-8") == output
    status, output, errors = _dst_call([*args, "--json"])
    assert status == 0 and errors == "" and json.loads(output) == report
    out_text = base / "report.txt"
    assert _dst_call([*args, "--out", str(out_text)]) == (0, text, "")
    assert out_text.read_text(encoding="utf-8") == text
    listed = vendor / DST_CRATES[0] / DST_FILES[0]
    before = listed.read_bytes() if listed.exists() else None
    for bad in (["--bogus"], [*args, "--out", str(vendor / "report.json")], [*args, "--out", str(listed)]):
        status, output, errors = _dst_call(bad)
        assert status == 2 and output == "" and "Traceback" not in errors
    assert not (vendor / "report.json").exists()
    assert (listed.read_bytes() if listed.exists() else None) == before


def _dst_manifests(vendor: Path, contents: dict[tuple[str, str], bytes]) -> None:
    beta, gamma = vendor / DST_CRATES[1] / MANIFEST_NAME, vendor / DST_CRATES[2] / MANIFEST_NAME
    saved = beta.read_text(encoding="utf-8"), gamma.read_text(encoding="utf-8")
    beta.write_text("{", encoding="utf-8")
    gamma.unlink()
    report = verify_vendor(vendor)
    keys = {(crate, path) for crate, path, _ in _dst_rows(report)}
    assert keys == {(DST_CRATES[1], MANIFEST_NAME), (DST_CRATES[2], MANIFEST_NAME)} and not report["ok"]
    assert report["crates_checked"] == len(DST_CRATES) and report["files_checked"] == len(DST_FILES)
    beta.write_text(saved[0], encoding="utf-8")
    gamma.write_text(saved[1], encoding="utf-8")
    _dst_clean(vendor, contents)


def _dst_unsafe(base: Path, vendor: Path, contents: dict[tuple[str, str], bytes]) -> None:
    alpha = {name: data for (crate, name), data in contents.items() if crate == "alpha"}
    outside, copy = base / "outside.txt", base / "lib-copy.rs"
    outside.write_bytes(b"secret")
    digest = hashlib.sha256(b"secret").hexdigest()
    _dst_manifest(vendor, "alpha", alpha, {"../../outside.txt": digest, str(outside): digest})
    found = {(crate, path) for crate, path, _ in _dst_rows(verify_vendor(vendor))}
    assert {("alpha", "../../outside.txt"), ("alpha", str(outside))} <= found
    _dst_manifest(vendor, "alpha", alpha)
    target = vendor / "alpha" / "src" / "lib.rs"
    copy.write_bytes(alpha["src/lib.rs"])
    target.unlink()
    target.symlink_to(copy)
    assert ("alpha", "src/lib.rs") in {(crate, path) for crate, path, _ in _dst_rows(verify_vendor(vendor))}
    target.unlink()
    target.write_bytes(alpha["src/lib.rs"])
    _dst_clean(vendor, contents)


def _dst_file_types(vendor: Path) -> None:
    crate = vendor / "size-check"
    crate.mkdir(parents=True)
    files = {"empty": b"", "chunks": b"a" * CHUNK_BYTES + b"b"}
    for name, data in files.items():
        (crate / name).write_bytes(data)
    _dst_manifest(vendor, crate.name, files)
    assert verify_vendor(vendor)["ok"]
    with (crate / "chunks").open("r+b") as handle:
        handle.seek(CHUNK_BYTES)
        handle.write(b"c")
    (crate / "empty").unlink()
    os.mkfifo(crate / "empty")
    assert _dst_rows(verify_vendor(vendor)) == [
        (crate.name, "chunks", "changed"), (crate.name, "empty", "not_regular")
    ]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.resolve()) as raw:
        base = Path(raw)
        _dst_file_types(base / "file-types")
        for seed in (0, 7, 31):
            vendor = base / f"vendor-{seed}"
            contents = _dst_build(vendor, random.Random(seed))
            _dst_clean(vendor, contents)
            _dst_cli(base, vendor, _dst_faults(vendor, contents, seed))
            for (crate, name), data in contents.items():
                (vendor / crate / name).write_bytes(data)
            _dst_clean(vendor, contents)
            assert _dst_call(["--vendor-dir", str(vendor), "--strict"])[0] == 0
            _dst_manifests(vendor, contents)
            _dst_unsafe(base, vendor, contents)


if __name__ == "__main__":
    raise SystemExit(main())
