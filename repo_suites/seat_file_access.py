from __future__ import annotations

import argparse
import errno
import json
import os
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_ARTIFACTS = 100_000
MAX_SCAN_ENTRIES = 1_000_000
MAX_DEPTH = 256
MAX_GROUPS = 1024
MAX_ID = 2**32 - 2
SEAT_ROLES = ("producer", "consumer")
STATUSES = ("ok", "traverse-denied", "read-denied", "missing", "not-directory", "not-file", "symlink")
READ_BITS = (stat.S_IRUSR, stat.S_IRGRP, stat.S_IROTH)
SEARCH_BITS = (stat.S_IXUSR, stat.S_IXGRP, stat.S_IXOTH)
Lstat = Callable[[str], os.stat_result]


class Seat(NamedTuple):
    uid: int
    gids: tuple[int, ...]


class Chain(NamedTuple):
    path: str
    directories: tuple[tuple[str, os.stat_result], ...]
    target: os.stat_result | None
    fault: tuple[str, str] | None


def _seat(raw: str) -> Seat:
    owner, colon, groups = raw.partition(":")
    parts = (owner, *groups.split(",")) if colon else ()
    if not 1 < len(parts) <= MAX_GROUPS + 1:
        raise argparse.ArgumentTypeError("expected UID:GID[,GID...]")
    if not all(part.isascii() and part.isdigit() for part in parts):
        raise argparse.ArgumentTypeError("expected decimal UID:GID[,GID...]")
    values = tuple(int(part, 10) for part in parts)
    if any(value > MAX_ID for value in values):
        raise argparse.ArgumentTypeError(f"ids must be at most {MAX_ID}")
    return Seat(values[0], tuple(dict.fromkeys(values[1:])))


def _artifact(raw: str) -> str:
    path = PurePosixPath(raw)
    if "\x00" in raw or path.is_absolute() or not 0 < len(path.parts) <= MAX_DEPTH or ".." in path.parts:
        raise argparse.ArgumentTypeError("expected a relative path inside the shared root without '..'")
    return path.as_posix()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_file_access",
        description="Probe shared artifact access for producer and consumer seat identities.",
        epilog=(
            "Evaluates POSIX mode bits only (no ACLs, capabilities other than uid 0, or mount options). "
            "Search permission is checked on the shared root and every directory below it; symlinks are "
            "never followed. Without --artifact every regular file under the root is probed."
        ),
    )
    parser.add_argument("--root", type=Path, required=True, metavar="DIR", help="shared artifact directory")
    parser.add_argument("--producer", type=_seat, required=True, metavar="UID:GID[,GID...]")
    parser.add_argument("--consumer", type=_seat, required=True, metavar="UID:GID[,GID...]")
    parser.add_argument(
        "--artifact", type=_artifact, action="append", default=[], metavar="PATH",
        help="artifact path relative to --root (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any seat cannot read an artifact")
    parser.add_argument("--out", type=Path, metavar="FILE", help="write the report outside --root")
    return parser


def _permits(info: os.stat_result, seat: Seat, bits: tuple[int, int, int]) -> bool:
    if seat.uid == 0:
        return True
    if info.st_uid == seat.uid:
        return bool(info.st_mode & bits[0])
    if info.st_gid in seat.gids:
        return bool(info.st_mode & bits[1])
    return bool(info.st_mode & bits[2])


def _chain(root: Path, relative: str, lstat: Lstat) -> Chain:
    parts = PurePosixPath(relative).parts
    assert 0 < len(parts) <= MAX_DEPTH
    root_info = lstat(os.fspath(root))
    assert stat.S_ISDIR(root_info.st_mode)
    directories: list[tuple[str, os.stat_result]] = [(".", root_info)]
    for index in range(len(parts)):
        current = PurePosixPath(*parts[: index + 1]).as_posix()
        try:
            info = lstat(os.fspath(root / current))
        except FileNotFoundError:
            return Chain(relative, tuple(directories), None, ("missing", current))
        if stat.S_ISLNK(info.st_mode):
            return Chain(relative, tuple(directories), None, ("symlink", current))
        if index == len(parts) - 1:
            if not stat.S_ISREG(info.st_mode):
                return Chain(relative, tuple(directories), None, ("not-file", current))
            return Chain(relative, tuple(directories), info, None)
        if not stat.S_ISDIR(info.st_mode):
            return Chain(relative, tuple(directories), None, ("not-directory", current))
        directories.append((current, info))
    raise AssertionError("unreachable")


def _verdict(chain: Chain, seat: Seat) -> dict[str, Any]:
    for relative, info in chain.directories:
        if not _permits(info, seat, SEARCH_BITS):
            return {"status": "traverse-denied", "at": relative}
    if chain.fault is not None:
        return {"status": chain.fault[0], "at": chain.fault[1]}
    assert chain.target is not None
    if not _permits(chain.target, seat, READ_BITS):
        return {"status": "read-denied", "at": chain.path}
    return {"status": "ok", "at": None}


def _row(root: Path, relative: str, seats: Mapping[str, Seat], lstat: Lstat) -> dict[str, Any]:
    chain = _chain(root, relative, lstat)
    target = chain.target
    row: dict[str, Any] = {
        "path": relative,
        "mode": None if target is None else f"{stat.S_IMODE(target.st_mode):04o}",
        "uid": None if target is None else target.st_uid,
        "gid": None if target is None else target.st_gid,
    }
    for role in SEAT_ROLES:
        row[role] = _verdict(chain, seats[role])
    return row


def build_report(
    root: Path,
    artifacts: Sequence[str],
    seats: Mapping[str, Seat],
    skipped: int = 0,
    lstat: Lstat = os.lstat,
) -> dict[str, Any]:
    assert root.is_absolute() and skipped >= 0
    assert tuple(sorted(seats)) == tuple(sorted(SEAT_ROLES))
    assert len(artifacts) <= MAX_ARTIFACTS
    rows = [_row(root, relative, seats, lstat) for relative in sorted(set(artifacts))]
    counts = {role: dict.fromkeys(STATUSES, 0) for role in SEAT_ROLES}
    for row in rows:
        for role in SEAT_ROLES:
            counts[role][row[role]["status"]] += 1
    ok = all(counts[role]["ok"] == len(rows) for role in SEAT_ROLES)
    assert all(sum(counts[role].values()) == len(rows) for role in SEAT_ROLES)
    return {
        "schema": SCHEMA,
        "ok": ok,
        "skipped": skipped,
        "seats": {role: {"uid": seats[role].uid, "gids": list(seats[role].gids)} for role in SEAT_ROLES},
        "counts": counts,
        "artifacts": rows,
    }


def _scan(root: Path) -> tuple[list[str], int]:
    found: list[str] = []
    skipped = 0
    seen = 0
    pending = [os.fspath(root)]
    while pending:
        assert len(pending) <= MAX_SCAN_ENTRIES
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                seen += 1
                if seen > MAX_SCAN_ENTRIES:
                    raise ValueError(f"shared root exceeds {MAX_SCAN_ENTRIES} entries")
                info = entry.stat(follow_symlinks=False)
                relative = Path(entry.path).relative_to(root).as_posix()
                if len(PurePosixPath(relative).parts) > MAX_DEPTH:
                    raise ValueError(f"path exceeds {MAX_DEPTH} components: {relative}")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                elif stat.S_ISREG(info.st_mode):
                    found.append(relative)
                else:
                    skipped += 1
                if len(found) > MAX_ARTIFACTS:
                    raise ValueError(f"shared root exceeds {MAX_ARTIFACTS} artifacts")
    return found, skipped


def _root(raw: Path) -> Path:
    path = raw.resolve(strict=True)
    if not path.is_dir():
        raise ValueError(f"shared root is not a directory: {raw}")
    return path


def _output(raw: Path | None, root: Path) -> Path | None:
    if raw is None:
        return None
    path = raw.resolve()
    if path.is_relative_to(root):
        raise ValueError("--out must be outside --root")
    return path


def _verdict_text(verdict: Mapping[str, Any]) -> str:
    if verdict["at"] is None:
        return verdict["status"]
    return f"{verdict['status']}@{json.dumps(verdict['at'])}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"ok={str(report['ok']).lower()} artifacts={len(report['artifacts'])} skipped={report['skipped']}"
    ]
    for role in SEAT_ROLES:
        seat = report["seats"][role]
        gids = ",".join(str(gid) for gid in seat["gids"])
        counts = " ".join(f"{status}={report['counts'][role][status]}" for status in STATUSES)
        lines.append(f"seat={role} uid={seat['uid']} gids={gids} {counts}")
    for row in report["artifacts"]:
        verdicts = " ".join(f"{role}={_verdict_text(row[role])}" for role in SEAT_ROLES)
        lines.append(f"path={json.dumps(row['path'])} mode={row['mode'] or '-'} {verdicts}")
    return "\n".join(lines)


def _execute(args: argparse.Namespace, lstat: Lstat) -> int:
    root = _root(args.root)
    out = _output(args.out, root)
    if len(args.artifact) > MAX_ARTIFACTS:
        raise ValueError(f"at most {MAX_ARTIFACTS} --artifact values")
    artifacts, skipped = (args.artifact, 0) if args.artifact else _scan(root)
    seats = {"producer": args.producer, "consumer": args.consumer}
    report = build_report(root, artifacts, seats, skipped, lstat)
    rendered = canon(report) if args.json else format_text(report)
    if out is None:
        print(rendered)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, os.lstat)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_call(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _fake_stat(kind: int, mode: int, uid: int, gid: int) -> os.stat_result:
    return os.stat_result((kind | mode, 1, 1, 1, uid, gid, 0, 0, 0, 0))


def _fake_lstat(table: Mapping[str, os.stat_result], fail: str | None = None) -> Lstat:
    def lstat(path: str) -> os.stat_result:
        if fail is not None and path.endswith(fail):
            raise PermissionError(errno.EACCES, "injected lstat failure", path)
        info = table.get(path)
        if info is None:
            raise FileNotFoundError(errno.ENOENT, "missing", path)
        return info

    return lstat


def _dst_table(base: Path, root_mode: int) -> dict[str, os.stat_result]:
    directory, regular, link = stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK
    entries = {
        ".": (directory, root_mode, 1000, 1000),
        "open": (directory, 0o755, 1000, 1000),
        "open/report.json": (regular, 0o644, 1000, 1000),
        "open/secret.bin": (regular, 0o600, 1000, 1000),
        "open/link": (link, 0o777, 1000, 1000),
        "private": (directory, 0o700, 1000, 1000),
        "private/log.txt": (regular, 0o644, 1000, 1000),
        "group": (directory, 0o750, 4000, 3000),
        "group/data.csv": (regular, 0o640, 4000, 3000),
        "owner-trap": (directory, 0o755, 1000, 1000),
        "owner-trap/file": (regular, 0o044, 2000, 1000),
    }
    return {
        os.fspath(base if relative == "." else base / relative): _fake_stat(*fields)
        for relative, fields in entries.items()
    }


DST_ARTIFACTS = (
    "private/log.txt", "open/report.json", "open/secret.bin", "group/data.csv", "owner-trap/file",
    "missing/x", "private/absent", "open", "open/link", "open/report.json/child", "open/report.json",
)
DST_EXPECTED = {
    "group/data.csv": ('traverse-denied@"group"', "ok"),
    "missing/x": ('missing@"missing"', 'missing@"missing"'),
    "open": ('not-file@"open"', 'not-file@"open"'),
    "open/link": ('symlink@"open/link"', 'symlink@"open/link"'),
    "open/report.json": ("ok", "ok"),
    "open/report.json/child": ('not-directory@"open/report.json"', 'not-directory@"open/report.json"'),
    "open/secret.bin": ("ok", 'read-denied@"open/secret.bin"'),
    "owner-trap/file": ("ok", 'read-denied@"owner-trap/file"'),
    "private/absent": ('missing@"private/absent"', 'traverse-denied@"private"'),
    "private/log.txt": ("ok", 'traverse-denied@"private"'),
}


def _dst_parsers() -> None:
    assert _seat("1000:1000,2000,1000") == Seat(1000, (1000, 2000))
    assert _seat("0:0") == Seat(0, (0,))
    for raw in ("", "1000", "1000:", "a:1", "-1:2", "1:+2", " 1:2", "1:2,", f"{MAX_ID + 1}:1"):
        try:
            _seat(raw)
        except argparse.ArgumentTypeError:
            continue
        raise AssertionError(f"seat accepted: {raw!r}")
    assert _artifact("a/./b") == "a/b" and _artifact("a/") == "a"
    for raw in ("", ".", "/abs", "..", "a/../b", "a\x00b"):
        try:
            _artifact(raw)
        except argparse.ArgumentTypeError:
            continue
        raise AssertionError(f"artifact accepted: {raw!r}")


def _dst_simulated() -> None:
    base = Path("/sim/shared")
    seats = {"producer": Seat(1000, (1000,)), "consumer": Seat(2000, (3000,))}
    lstat = _fake_lstat(_dst_table(base, 0o755))
    report = build_report(base, DST_ARTIFACTS, seats, lstat=lstat)
    assert canon(report) == canon(build_report(base, tuple(reversed(DST_ARTIFACTS)), seats, lstat=lstat))
    observed = {
        row["path"]: (_verdict_text(row["producer"]), _verdict_text(row["consumer"])) for row in report["artifacts"]
    }
    assert observed == DST_EXPECTED and not report["ok"]
    assert [row["path"] for row in report["artifacts"]] == sorted(DST_EXPECTED)
    assert report["counts"]["producer"]["ok"] == 4 and report["counts"]["producer"]["traverse-denied"] == 1
    assert report["counts"]["consumer"]["traverse-denied"] == 2 and report["counts"]["consumer"]["read-denied"] == 2
    closed = build_report(base, DST_ARTIFACTS, seats, lstat=_fake_lstat(_dst_table(base, 0o700)))
    assert all(row["consumer"] == {"status": "traverse-denied", "at": "."} for row in closed["artifacts"])
    assert [row["producer"] for row in closed["artifacts"]] == [row["producer"] for row in report["artifacts"]]
    superuser = {"producer": Seat(0, (0,)), "consumer": Seat(0, (0,))}
    privileged = build_report(base, DST_ARTIFACTS, superuser, lstat=lstat)
    assert privileged["counts"]["consumer"]["ok"] == 5 and privileged["counts"]["consumer"]["missing"] == 2
    healthy = build_report(base, ("open/report.json",), seats, lstat=lstat)
    assert healthy["ok"] and healthy["artifacts"][0]["mode"] == "0644"
    assert build_report(base, (), seats, lstat=lstat)["ok"]
    try:
        build_report(base, DST_ARTIFACTS, seats, lstat=_fake_lstat(_dst_table(base, 0o755), "private/log.txt"))
    except PermissionError as exc:
        assert "injected" in str(exc)
    else:
        raise AssertionError("injected lstat failure was swallowed")


def _dst_fixture(shared: Path) -> None:
    (shared / "out").mkdir(parents=True)
    (shared / "locked").mkdir()
    (shared / "out/a.json").write_text("{}", encoding="utf-8")
    (shared / "locked/b.json").write_text("{}", encoding="utf-8")
    (shared / "c.bin").write_bytes(b"x")
    (shared / "link").symlink_to("out/a.json")
    modes = {".": 0o755, "out": 0o755, "out/a.json": 0o644, "locked": 0o700, "locked/b.json": 0o644, "c.bin": 0o600}
    for relative, mode in modes.items():
        (shared / relative).chmod(mode)


def _dst_real_reports(shared: Path, base: tuple[str, ...], outfile: Path) -> None:
    code, output, errors = _dst_call((*base, "--json", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert report["skipped"] == 1 and not report["ok"]
    assert [row["path"] for row in report["artifacts"]] == ["c.bin", "locked/b.json", "out/a.json"]
    assert [row["producer"]["status"] for row in report["artifacts"]] == ["ok", "ok", "ok"]
    consumer = [_verdict_text(row["consumer"]) for row in report["artifacts"]]
    assert consumer == ['read-denied@"c.bin"', 'traverse-denied@"locked"', "ok"]
    assert _dst_call((*base, "--json")) == (0, output, "")
    code, output, errors = _dst_call((*base, "--artifact", "out/a.json", "--strict"))
    assert code == 0 and errors == "" and 'path="out/a.json"' in output and "ok=true" in output
    code, output, errors = _dst_call((*base, "--out", os.fspath(outfile)))
    assert code == 0 and output == "" and errors == ""
    assert 'consumer=traverse-denied@"locked"' in outfile.read_text(encoding="utf-8")
    code, output, errors = _dst_call((*base, "--out", os.fspath(shared / "report.txt")))
    assert code == 2 and output == "" and "outside --root" in errors
    assert not (shared / "report.txt").exists()


def _dst_real_failures(shared: Path, base: tuple[str, ...]) -> None:
    seats = base[2:]
    for argv in (
        ("--root", os.fspath(shared / "missing"), *seats),
        ("--root", os.fspath(shared / "c.bin"), *seats),
        (*base, "--artifact", "../escape"),
        ("--root", os.fspath(shared), "--producer", "x:y", "--consumer", "1:1"),
        ("--root", os.fspath(shared), "--consumer", "1:1"),
    ):
        code, output, errors = _dst_call(argv)
        assert code == 2 and output == "" and "error:" in errors
    with patch.object(os, "scandir", side_effect=PermissionError("injected scan failure")):
        code, output, errors = _dst_call((*base, "--strict"))
    assert code == 2 and output == "" and "injected scan failure" in errors
    real = os.lstat

    def flaky(path: Any, *rest: Any, **options: Any) -> os.stat_result:
        if os.fspath(path).endswith("b.json"):
            raise OSError(errno.EIO, "injected io failure", path)
        return real(path, *rest, **options)

    with patch.object(os, "lstat", side_effect=flaky):
        code, output, errors = _dst_call((*base, "--artifact", "locked/b.json"))
    assert code == 2 and output == "" and "injected io failure" in errors
    code, output, errors = _dst_call(("--help",))
    assert code == 0 and "--consumer" in output and errors == ""


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_parsers()
    _dst_simulated()
    consumer_uid = consumer_gid = 4242424
    assert consumer_uid != os.getuid() and consumer_gid != os.getgid()
    with tempfile.TemporaryDirectory(dir=root) as raw:
        workspace = Path(raw)
        shared = workspace / "shared"
        _dst_fixture(shared)
        base = (
            "--root", os.fspath(shared),
            "--producer", f"{os.getuid()}:{os.getgid()}",
            "--consumer", f"{consumer_uid}:{consumer_gid}",
        )
        _dst_real_reports(shared, base, workspace / "reports" / "access.txt")
        _dst_real_failures(shared, base)
    args = build_parser().parse_args(("--root", ".", "--producer", "1:1", "--consumer", "2:2"))
    assert args.artifact == [] and args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
