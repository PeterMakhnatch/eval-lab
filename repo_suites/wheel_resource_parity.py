from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import re
import shutil
import stat
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from . import builder
from .rt_common import canon

SCHEMA = 1
DEFAULT_PACKAGE = "repo_suites"
REGRESSIONS_NAME = "sim_regressions.json"
STATUSES = ("same", "missing", "different", "source_missing", "invalid")
MAX_RESOURCES = 4_096
MAX_RESOURCE_BYTES = 64 << 20
MAX_WHEEL_MEMBERS = 65_536
MAX_INSTALL_BYTES = 1 << 30
_ABSENT = "absent"
_PACKAGE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_WHEEL_METADATA = re.compile(r"([^/]+)\.dist-info/WHEEL")
_DATA_SITE_DIRS = ("purelib", "platlib")


def declared_resources() -> tuple[str, ...]:
    names = {
        *builder.HUB_MODULES, *builder.SEAT_MODULES, *builder.VERIFIER_MODULES, REGRESSIONS_NAME,
    }
    assert 0 < len(names) <= MAX_RESOURCES
    return tuple(sorted(names))


def _safe_rel(value: str) -> bool:
    return (
        bool(value)
        and "\\" not in value
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


def _select_resources(package: str, requested: Sequence[str]) -> tuple[str, ...]:
    if _PACKAGE.fullmatch(package) is None:
        raise ValueError(f"invalid package name: {package!r}")
    if not requested and package != DEFAULT_PACKAGE:
        raise ValueError(f"package {package} declares no resources; name each one explicitly")
    names = tuple(sorted(set(requested))) if requested else declared_resources()
    if len(names) > MAX_RESOURCES:
        raise ValueError(f"too many resources (maximum {MAX_RESOURCES})")
    for name in names:
        if not _safe_rel(name):
            raise ValueError(f"resource is not a relative path inside the package: {name!r}")
    return names


def _site_rel(name: str, data_root: str) -> str | None:
    if not name.startswith(data_root):
        return name
    category, _, rest = name[len(data_root):].partition("/")
    return rest if category in _DATA_SITE_DIRS and rest else None


def _wheel_plan(archive: zipfile.ZipFile, package: str) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > MAX_WHEEL_MEMBERS:
        raise ValueError(f"wheel exceeds {MAX_WHEEL_MEMBERS} members")
    stems = [match[1] for info in infos if (match := _WHEEL_METADATA.fullmatch(info.filename))]
    if len(stems) != 1:
        raise ValueError(f"expected exactly one .dist-info/WHEEL member, found {len(stems)}")
    data_root = f"{stems[0]}.data/"
    plan: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        rel = _site_rel(info.filename, data_root)
        if rel is None or info.is_dir() or rel.split("/", 1)[0] != package:
            continue
        if not _safe_rel(rel):
            raise ValueError(f"unsafe wheel member: {info.filename!r}")
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError(f"wheel member is a symbolic link: {info.filename!r}")
        if rel in plan:
            raise ValueError(f"wheel installs {rel!r} more than once")
        plan[rel] = info
    if sum(info.file_size for info in plan.values()) > MAX_INSTALL_BYTES:
        raise ValueError(f"package {package} exceeds the install limit of {MAX_INSTALL_BYTES} bytes")
    return plan


def install_wheel(wheel: Path, package: str, site: Path) -> int:
    assert site.is_dir() and not any(site.iterdir()), "an isolated install needs an empty directory"
    try:
        with zipfile.ZipFile(wheel) as archive:
            plan = _wheel_plan(archive, package)
            for rel, info in plan.items():
                target = site / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as member, target.open("xb") as handle:
                    shutil.copyfileobj(member, handle)
    except (zipfile.BadZipFile, zlib.error) as error:
        raise ValueError(f"cannot install wheel {wheel.name}: {error}") from error
    return len(plan)


def _load(path: Path, root: Path | None) -> tuple[bytes | None, str]:
    try:
        resolved = Path(os.path.realpath(path, strict=True))
        if root is not None and not resolved.is_relative_to(root):
            return None, "resolves outside the install"
        metadata = resolved.stat()
        if not stat.S_ISREG(metadata.st_mode):
            return None, "not a regular file"
        if metadata.st_size > MAX_RESOURCE_BYTES:
            return None, f"exceeds {MAX_RESOURCE_BYTES} bytes"
        return resolved.read_bytes(), ""
    except (FileNotFoundError, NotADirectoryError):
        return None, _ABSENT
    except OSError as error:
        return None, error.strerror or type(error).__name__


def _side(data: bytes | None) -> dict[str, Any]:
    if data is None:
        return {"bytes": None, "sha256": None}
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _compare(rel: str, source: Path, installed: Path, site: Path) -> dict[str, Any]:
    left, left_detail = _load(source / rel, None)
    right, right_detail = _load(installed / rel, site)
    if left is None:
        absent = left_detail == _ABSENT
        status, detail = ("source_missing", "") if absent else ("invalid", f"source: {left_detail}")
    elif right is None:
        absent = right_detail == _ABSENT
        status, detail = ("missing", "") if absent else ("invalid", f"install: {right_detail}")
    else:
        status, detail = ("same" if left == right else "different"), ""
    source_side = _side(left)
    install_side = source_side if status == "same" else _side(right)
    return {"path": rel, "status": status, "detail": detail,
            "source": source_side, "install": install_side}


def build_report(
    source: Path, site: Path, package: str, resources: Sequence[str], install: Mapping[str, Any],
) -> dict[str, Any]:
    assert 0 < len(resources) <= MAX_RESOURCES
    source = Path(os.path.realpath(source, strict=True))
    site = Path(os.path.realpath(site, strict=True))
    if not source.is_dir():
        raise ValueError(f"source package is not a directory: {source}")
    if not site.is_dir():
        raise ValueError(f"install location is not a directory: {site}")
    installed = site / package
    if Path(os.path.realpath(installed)) == source:
        raise ValueError(f"install resolves to the source package and is not isolated: {installed}")
    rows = [_compare(rel, source, installed, site) for rel in resources]
    counts = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    assert sum(counts.values()) == len(rows)
    return {
        "schema": SCHEMA,
        "ok": counts["same"] == len(rows),
        "package": package,
        "install": dict(install),
        "counts": counts,
        "missing": [row["path"] for row in rows if row["status"] == "missing"],
        "different": [row["path"] for row in rows if row["status"] == "different"],
        "resources": rows,
    }


def check_parity(
    source: Path, package: str = DEFAULT_PACKAGE, resources: Sequence[str] = (), *,
    wheel: Path | None = None, site: Path | None = None, scratch: Path | None = None,
) -> dict[str, Any]:
    if (wheel is None) == (site is None):
        raise ValueError("give exactly one of a wheel or an installed site directory")
    names = _select_resources(package, resources)
    if site is not None:
        install = {"kind": "site", "wheel": None, "package_files": None}
        return build_report(source, site, package, names, install)
    assert wheel is not None
    with tempfile.TemporaryDirectory(prefix="rs-wheel-parity-", dir=scratch) as raw:
        files = install_wheel(wheel, package, Path(raw))
        install = {"kind": "wheel", "wheel": wheel.name, "package_files": files}
        return build_report(source, Path(raw), package, names, install)


def format_text(report: Mapping[str, Any]) -> str:
    install = report["install"]
    origin = f"wheel {install['wheel']}" if install["kind"] == "wheel" else "site directory"
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [f"Wheel resource parity: {verdict} (package {report['package']}, {origin})"]
    for row in report["resources"]:
        line = f"{row['status']} {row['path']}"
        if row["status"] == "different":
            left, right = row["source"], row["install"]
            line += (
                f": source sha256={left['sha256']} bytes={left['bytes']}"
                f" install sha256={right['sha256']} bytes={right['bytes']}"
            )
        elif row["detail"]:
            line += f": {row['detail']}"
        lines.append(line)
    lines.append(" ".join(f"{status}={report['counts'][status]}" for status in STATUSES))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.wheel_resource_parity",
        description="Compare declared runtime resources in the source package with an isolated "
                    "wheel install, and name each resource that the install lacks or changes.",
    )
    parser.add_argument("--source", type=Path, default=builder.RUNTIME_DIR, metavar="DIR",
                        help="source package directory (default: this package)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--wheel", type=Path, metavar="FILE",
                        help="install the package files of this wheel into a new temporary directory")
    target.add_argument("--site", type=Path, metavar="DIR",
                        help="use this site-packages directory of an isolated install")
    parser.add_argument("--package", default=DEFAULT_PACKAGE, metavar="NAME",
                        help=f"top-level import package (default: {DEFAULT_PACKAGE})")
    parser.add_argument("--resource", action="append", default=[], metavar="PATH",
                        help="resource path relative to the package; repeatable (default: the "
                             f"runtime modules and regression seeds that {DEFAULT_PACKAGE} reads)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless every resource is byte-identical in the install")
    parser.add_argument("--out", type=Path, metavar="FILE", help="also write the report to FILE")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_parity(
            args.source, args.package, args.resource, wheel=args.wheel, site=args.site
        )
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


_DST_SEEDS = (1729, 20261207, 7)
_DST_PACKAGE = "parity_pkg"
_DST_DIST = "parity_pkg-1.0"
_DST_WHEEL = f"{_DST_DIST}-py3-none-any.whl"
_DST_RESOURCES = ("data/blob.bin", "data/table.json", "notes.txt", "rt_alpha.py")
_DST_TIME = (2024, 1, 1, 0, 0, 0)
_DST_WHEEL_FILE = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\n"


def _dst_cli(argv: Sequence[str], expected: int) -> tuple[str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    assert code == expected, (argv, code, output.getvalue(), errors.getvalue())
    assert (code == 2) == ("error:" in errors.getvalue())
    assert code != 2 or output.getvalue() == ""
    return output.getvalue(), errors.getvalue()


def _dst_wheel(path: Path, members: Mapping[str, bytes], links: Sequence[str] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name in sorted(members):
            info = zipfile.ZipInfo(name, _DST_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = stat.S_IFLNK | 0o777 if name in links else stat.S_IFREG | 0o644
            info.external_attr = mode << 16
            archive.writestr(info, members[name])
    return path


def _dst_source(package_dir: Path, rng: random.Random) -> dict[str, bytes]:
    files = {
        "__init__.py": b"",
        "rt_alpha.py": b"VALUE = 1\n",
        "data/table.json": b'{"rows": [1, 2, 3]}\n',
        "data/blob.bin": rng.randbytes(257),
        "notes.txt": "line one\nna\u00efve line two\n".encode(),
    }
    for rel, data in files.items():
        target = package_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    assert all(files[rel] for rel in _DST_RESOURCES)
    return files


def _dst_members(files: Mapping[str, bytes]) -> dict[str, bytes]:
    members = {f"{_DST_PACKAGE}/{rel}": data for rel, data in files.items()}
    members[f"{_DST_DIST}.dist-info/WHEEL"] = _DST_WHEEL_FILE
    members[f"{_DST_DIST}.dist-info/METADATA"] = b"Metadata-Version: 2.1\nName: parity-pkg\n"
    members[f"{_DST_DIST}.data/scripts/parity"] = b"#!python\n"
    members["other_pkg/rt_alpha.py"] = b"VALUE = 2\n"
    return members


def _dst_args(package_dir: Path) -> list[str]:
    args = ["--source", str(package_dir), "--package", _DST_PACKAGE]
    for rel in reversed(_DST_RESOURCES):
        args.extend(("--resource", rel))
    return args


def _dst_happy(base: Path, args: list[str], files: Mapping[str, bytes]) -> dict[str, Any]:
    members = _dst_members(files)
    moved = members.pop(f"{_DST_PACKAGE}/data/blob.bin")
    members[f"{_DST_DIST}.data/purelib/{_DST_PACKAGE}/data/blob.bin"] = moved
    wheel = _dst_wheel(base / "clean" / _DST_WHEEL, members)
    selected = [*args, "--wheel", str(wheel)]
    stdout, _ = _dst_cli([*selected, "--json", "--strict"], 0)
    report = json.loads(stdout)
    assert stdout == canon(report) + "\n" and report["ok"] and report["schema"] == SCHEMA
    assert report["install"] == {"kind": "wheel", "wheel": _DST_WHEEL, "package_files": len(files)}
    assert [row["path"] for row in report["resources"]] == list(_DST_RESOURCES)
    assert report["counts"] == {**dict.fromkeys(STATUSES, 0), "same": len(_DST_RESOURCES)}
    assert not report["missing"] and not report["different"]
    for row in report["resources"]:
        data = files[row["path"]]
        assert row["status"] == "same" and row["source"] == row["install"]
        assert row["source"] == {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    target = base / "nested" / "report.json"
    assert _dst_cli([*selected, "--json", "--out", str(target)], 0)[0] == stdout
    assert target.read_text(encoding="utf-8") == stdout
    text, _ = _dst_cli(selected, 0)
    assert text.startswith("Wheel resource parity: PASS") and "same rt_alpha.py\n" in text
    scratch = base / "scratch"
    scratch.mkdir()
    direct = check_parity(Path(args[1]), _DST_PACKAGE, _DST_RESOURCES, wheel=wheel, scratch=scratch)
    assert direct == report and not any(scratch.iterdir())
    return report


def _dst_mutate(data: bytes, rng: random.Random) -> tuple[bytes, int]:
    kind = rng.choice(("flip", "append", "truncate"))
    if kind == "append":
        return data + b"\r", 1
    if kind == "truncate":
        return b"", -len(data)
    changed = bytearray(data)
    changed[rng.randrange(len(changed))] ^= 1 << rng.randrange(8)
    return bytes(changed), 0


def _dst_faults(
    base: Path, args: list[str], files: Mapping[str, bytes], rng: random.Random
) -> dict[str, Any]:
    dropped, altered = rng.sample(_DST_RESOURCES, 2)
    members = _dst_members(files)
    del members[f"{_DST_PACKAGE}/{dropped}"]
    mutated, growth = _dst_mutate(files[altered], rng)
    members[f"{_DST_PACKAGE}/{altered}"] = mutated
    wheel = _dst_wheel(base / "faulty" / _DST_WHEEL, members)
    selected = [*args, "--wheel", str(wheel)]
    stdout, _ = _dst_cli([*selected, "--json", "--strict"], 1)
    assert _dst_cli([*selected, "--json"], 0)[0] == stdout
    report = json.loads(stdout)
    assert not report["ok"] and report["missing"] == [dropped] and report["different"] == [altered]
    assert report["counts"] == {
        **dict.fromkeys(STATUSES, 0), "same": len(_DST_RESOURCES) - 2, "missing": 1, "different": 1,
    }
    rows = {row["path"]: row for row in report["resources"]}
    assert rows[dropped]["install"] == {"bytes": None, "sha256": None}
    assert rows[dropped]["source"]["bytes"] == len(files[dropped])
    assert rows[altered]["install"]["bytes"] - rows[altered]["source"]["bytes"] == growth
    assert rows[altered]["install"]["sha256"] == hashlib.sha256(mutated).hexdigest()
    assert rows[altered]["install"]["sha256"] != rows[altered]["source"]["sha256"]
    text, _ = _dst_cli([*selected, "--strict"], 1)
    assert text.startswith("Wheel resource parity: FAIL")
    assert f"missing {dropped}\n" in text and f"different {altered}: source sha256=" in text
    return report


def _dst_site(
    base: Path, args: list[str], files: Mapping[str, bytes], rng: random.Random
) -> dict[str, Any]:
    wheel = _dst_wheel(base / "site-wheel" / _DST_WHEEL, _dst_members(files))
    site = base / "site"
    site.mkdir()
    assert install_wheel(wheel, _DST_PACKAGE, site) == len(files)
    assert sorted(path.name for path in site.iterdir()) == [_DST_PACKAGE]
    selected = [*args, "--site", str(site), "--json"]
    clean = json.loads(_dst_cli([*selected, "--strict"], 0)[0])
    assert clean["ok"] and clean["install"] == {"kind": "site", "wheel": None, "package_files": None}
    gone, linked, shadowed = rng.sample(_DST_RESOURCES, 3)
    installed = site / _DST_PACKAGE
    source = Path(args[1]).resolve()
    (installed / gone).unlink()
    (installed / linked).unlink()
    (installed / linked).symlink_to(source / linked)
    (installed / shadowed).unlink()
    (installed / shadowed).mkdir()
    report = json.loads(_dst_cli([*selected, "--resource", "ghost.txt", "--strict"], 1)[0])
    statuses = {row["path"]: (row["status"], row["detail"]) for row in report["resources"]}
    assert statuses.pop(gone) == ("missing", "")
    assert statuses.pop(linked) == ("invalid", "install: resolves outside the install")
    assert statuses.pop(shadowed) == ("invalid", "install: not a regular file")
    assert statuses.pop("ghost.txt") == ("source_missing", "")
    assert list(statuses.values()) == [("same", "")]
    assert report["missing"] == [gone] and not report["different"] and not report["ok"]
    _, errors = _dst_cli([*args, "--site", str(source.parent)], 2)
    assert "not isolated" in errors
    alias = base / "alias-site"
    alias.mkdir()
    (alias / _DST_PACKAGE).symlink_to(source, target_is_directory=True)
    assert "not isolated" in _dst_cli([*args, "--site", str(alias)], 2)[1]
    return report


def _dst_corrupt(wheel: Path, member: str) -> bytes:
    data = bytearray(wheel.read_bytes())
    with zipfile.ZipFile(wheel) as archive:
        offset = archive.getinfo(member).header_offset + 30 + len(member.encode("utf-8")) + 4
    data[offset] ^= 0xFF
    return bytes(data)


def _dst_bad_wheels(base: Path, args: list[str], files: Mapping[str, bytes]) -> None:
    members = _dst_members(files)
    marker = f"{_DST_DIST}.dist-info/WHEEL"
    blob = f"{_DST_PACKAGE}/data/blob.bin"
    clean = _dst_wheel(base / "bad" / "clean" / _DST_WHEEL, members)
    cases: dict[str, dict[str, bytes]] = {
        "no-metadata": {name: data for name, data in members.items() if name != marker},
        "two-metadata": {**members, "extra-2.0.dist-info/WHEEL": _DST_WHEEL_FILE},
        "traversal": {**members, f"{_DST_PACKAGE}/../escape.txt": b"escape"},
        "duplicate": {**members, f"{_DST_DIST}.data/platlib/{_DST_PACKAGE}/notes.txt": b"again"},
        "collision": {**members, f"{_DST_PACKAGE}/notes.txt/child": b"child"},
        "symlink": members,
    }
    wheels = {
        name: _dst_wheel(base / "bad" / name / _DST_WHEEL, case, (blob,) if name == "symlink" else ())
        for name, case in cases.items()
    }
    for name, payload in (
        ("not-zip", b"not a wheel"),
        ("truncated", clean.read_bytes()[: clean.stat().st_size // 2]),
        ("bit-rot", _dst_corrupt(clean, blob)),
    ):
        wheels[name] = base / "bad" / name / _DST_WHEEL
        wheels[name].parent.mkdir()
        wheels[name].write_bytes(payload)
    wheels["absent"] = base / "bad" / "absent" / _DST_WHEEL
    assert len(wheels) == 10
    out = base / "bad" / "report.json"
    for name in sorted(wheels):
        argv = [*args, "--wheel", str(wheels[name]), "--json", "--strict", "--out", str(out)]
        _dst_cli(argv, 2)
        assert not out.exists(), name


def _dst_usage(base: Path, args: list[str]) -> None:
    stdout, errors = _dst_cli(["--help"], 0)
    assert errors == "" and all(
        flag in stdout
        for flag in ("--source", "--wheel", "--site", "--package", "--resource", "--json", "--strict", "--out")
    )
    wheel, site = str(base / "clean" / _DST_WHEEL), str(base / "site")
    source = ["--source", args[1]]
    for argv in (
        args,
        [*args, "--wheel", wheel, "--site", site],
        [*args, "--wheel", wheel, "--resource", "../notes.txt"],
        [*args, "--wheel", wheel, "--resource", "/notes.txt"],
        [*args, "--wheel", wheel, "--resource", "data/"],
        [*source, "--wheel", wheel, "--package", "parity-pkg", "--resource", "notes.txt"],
        [*source, "--wheel", wheel, "--package", _DST_PACKAGE],
        ["--source", str(base / "absent"), "--wheel", wheel, "--package", _DST_PACKAGE, "--resource", "x"],
        ["--source", str(Path(args[1]) / "notes.txt"), "--site", site, "--package", _DST_PACKAGE,
         "--resource", "x"],
        [*args, "--site", str(base / "absent")],
        [*args, "--wheel"],
    ):
        _dst_cli(argv, 2)
    for chosen in ({}, {"wheel": Path(wheel), "site": Path(site)}):
        try:
            check_parity(Path(args[1]), _DST_PACKAGE, _DST_RESOURCES, **chosen)
        except ValueError as error:
            assert "exactly one" in str(error)
        else:
            raise AssertionError(chosen)


def _dst_scenario(base: Path, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    package_dir = base / "src" / _DST_PACKAGE
    files = _dst_source(package_dir, rng)
    args = _dst_args(package_dir)
    reports = [
        _dst_happy(base, args, files),
        _dst_faults(base, args, files, rng),
        _dst_site(base, args, files, rng),
    ]
    _dst_bad_wheels(base, args, files)
    _dst_usage(base, args)
    return reports


def _dst_declared(base: Path) -> None:
    names = declared_resources()
    assert REGRESSIONS_NAME in names and set(builder.HUB_MODULES) <= set(names)
    assert list(names) == sorted(set(names))
    members = {f"{DEFAULT_PACKAGE}/{name}": (builder.RUNTIME_DIR / name).read_bytes() for name in names}
    members["eval_lab-0.1.0.dist-info/WHEEL"] = _DST_WHEEL_FILE
    wheel = _dst_wheel(base / "full" / "eval_lab-0.1.0-py3-none-any.whl", members)
    report = json.loads(_dst_cli(["--wheel", str(wheel), "--json", "--strict"], 0)[0])
    assert report["ok"] and report["package"] == DEFAULT_PACKAGE
    assert [row["path"] for row in report["resources"]] == list(names)
    assert report["install"]["package_files"] == len(names)
    del members[f"{DEFAULT_PACKAGE}/{REGRESSIONS_NAME}"]
    wheel = _dst_wheel(base / "ignored" / "eval_lab-0.1.0-py3-none-any.whl", members)
    report = json.loads(_dst_cli(["--wheel", str(wheel), "--json", "--strict"], 1)[0])
    assert report["missing"] == [REGRESSIONS_NAME] and not report["different"]
    assert report["counts"]["same"] == len(names) - 1
    _dst_cli(["--site", str(builder.RUNTIME_DIR.parent), "--strict"], 2)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-wheel-parity-dst-", dir=root) as raw:
        base = Path(raw)
        for seed in _DST_SEEDS:
            first = _dst_scenario(base / f"seed-{seed}-a", seed)
            second = _dst_scenario(base / f"seed-{seed}-b", seed)
            assert first == second and len(first) == 3
        _dst_declared(base / "declared")


if __name__ == "__main__":
    raise SystemExit(main())
