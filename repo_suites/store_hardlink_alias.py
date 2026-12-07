from __future__ import annotations

import argparse
import errno
import io
import json
import os
import random
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
WAL_SUFFIX = "-wal"
SIDECARS = (WAL_SUFFIX, "-shm", "-journal")
MAX_DEPTH = 256
MAX_ENTRIES = 5_000_000
MAX_ROOTS = 4096
DST_SEEDS = (3, 17, 2026)
Identity = tuple[int, int]
EntryKey = tuple[int, int, str]
StatFn = Callable[[str], os.stat_result]
ErrorRow = dict[str, str]


@dataclass(frozen=True, slots=True)
class Options:
    suffixes: tuple[str, ...] = (".db", ".sqlite", ".sqlite3")
    max_depth: int = 32
    max_entries: int = 200_000


@dataclass(frozen=True, slots=True)
class Name:
    path: str
    resolved: str
    source: str
    identity: Identity
    entry: EntryKey
    nlink: int


DEFAULTS = Options()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_hardlink_alias",
        description="Find store paths that name the same SQLite inode through hard links but derive different WAL paths.",
        epilog="Only lstat, readlink and directory listing calls are used; no database, WAL or other sidecar is opened. "
        "Symbolic links that resolve to 1 directory entry share 1 WAL path and are not failures. "
        "A store whose other hard links are outside the given paths fails unless --allow-unseen-links is set.",
    )
    parser.add_argument("paths", nargs="+", type=Path, metavar="PATH", help="store file, or directory to search for stores")
    parser.add_argument("--suffix", action="append", metavar="EXT",
                        help=f"store filename suffix in directories (repeatable; default: {' '.join(DEFAULTS.suffixes)})")
    parser.add_argument("--max-depth", type=int, default=DEFAULTS.max_depth, metavar="N",
                        help=f"deepest directory level below a given directory (0 to {MAX_DEPTH})")
    parser.add_argument("--max-entries", type=int, default=DEFAULTS.max_entries, metavar="N",
                        help=f"most directory entries to list in 1 scan (1 to {MAX_ENTRIES})")
    parser.add_argument("--allow-unseen-links", action="store_true", help="accept stores with hard links outside the given paths")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the report is not ok")
    parser.add_argument("--out", type=Path, metavar="FILE", help="also write the report to this file (never a store or a sidecar)")
    return parser


def _show(path: str) -> str:
    return os.fsencode(path).decode("utf-8", "backslashreplace")


def _error(path: str, exc: Exception) -> ErrorRow:
    reason = (exc.strerror if isinstance(exc, OSError) else None) or str(exc)
    return {"path": _show(path), "error": reason or type(exc).__name__}


def _validate(roots: Sequence[str], options: Options) -> None:
    suffixes_ok = bool(options.suffixes) and all(
        len(s) > 1 and s[0] == "." and "/" not in s and "\0" not in s for s in options.suffixes)
    for passed, message in (
        (0 < len(roots) <= MAX_ROOTS, f"expected 1 to {MAX_ROOTS} paths"),
        (suffixes_ok, "--suffix must be a filename suffix such as .db"),
        (0 <= options.max_depth <= MAX_DEPTH, f"--max-depth must be from 0 to {MAX_DEPTH}"),
        (0 < options.max_entries <= MAX_ENTRIES, f"--max-entries must be from 1 to {MAX_ENTRIES}"),
    ):
        if not passed:
            raise ValueError(message)


def _discover(
    roots: Sequence[str], options: Options, errors: list[ErrorRow]
) -> tuple[list[tuple[str, str]], list[str]]:
    _validate(roots, options)
    candidates: list[tuple[str, str]] = []
    others: list[str] = []
    pending: list[tuple[str, int]] = []
    for root in roots:
        if os.path.isdir(root):
            pending.append((root, 0))
        elif os.path.lexists(root):
            candidates.append((root, "argument"))
        else:
            raise ValueError(f"path does not exist: {_show(root)}")
    seen = 0
    while pending:
        assert len(pending) <= options.max_entries + len(roots)
        directory, depth = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    seen += 1
                    if seen > options.max_entries:
                        raise ValueError(f"scan exceeds --max-entries {options.max_entries}")
                    if entry.is_dir(follow_symlinks=False):
                        if depth >= options.max_depth:
                            raise ValueError(f"directory tree exceeds --max-depth {options.max_depth}: {_show(entry.path)}")
                        pending.append((entry.path, depth + 1))
                    elif entry.name.endswith(options.suffixes):
                        candidates.append((entry.path, "suffix"))
                    elif entry.is_file(follow_symlinks=False):
                        others.append(entry.path)
        except OSError as exc:
            errors.append(_error(directory, exc))
    return candidates, others


def _probe(path: str, source: str, lstat: StatFn, parents: dict[str, Identity]) -> Name:
    resolved = os.path.realpath(path, strict=True)
    info = lstat(resolved)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    directory, base = os.path.split(resolved)
    if directory not in parents:
        parent = lstat(directory)
        parents[directory] = (parent.st_dev, parent.st_ino)
    return Name(path, resolved, source, (info.st_dev, info.st_ino), (*parents[directory], base), info.st_nlink)


def _unseen(names: Iterable[Name]) -> dict[Identity, int]:
    entries: dict[Identity, set[EntryKey]] = {}
    nlink: dict[Identity, int] = {}
    for name in names:
        entries.setdefault(name.identity, set()).add(name.entry)
        nlink[name.identity] = max(nlink.get(name.identity, 0), name.nlink)
    return {key: nlink[key] - len(seen) for key, seen in entries.items() if nlink[key] > len(seen)}


def _find_links(
    names: dict[str, Name], others: Sequence[str], lstat: StatFn, parents: dict[str, Identity], errors: list[ErrorRow],
) -> None:
    missing = _unseen(names.values())
    known = {name.entry for name in names.values()}
    for path in others:
        if not missing:
            return
        try:
            info = lstat(path)
            if (info.st_dev, info.st_ino) not in missing or path in names:
                continue
            name = _probe(path, "link", lstat, parents)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            errors.append(_error(path, exc))
            continue
        if name.identity in missing and name.entry not in known:
            known.add(name.entry)
            names[path] = name
            missing[name.identity] -= 1
            if not missing[name.identity]:
                del missing[name.identity]


def collect(
    roots: Sequence[str], options: Options = DEFAULTS, lstat: StatFn = os.lstat
) -> tuple[list[Name], list[ErrorRow]]:
    errors: list[ErrorRow] = []
    candidates, others = _discover(roots, options, errors)
    assert len(candidates) + len(others) <= options.max_entries + len(roots)
    parents: dict[str, Identity] = {}
    names: dict[str, Name] = {}
    for path, source in candidates:
        if path in names:
            continue
        try:
            names[path] = _probe(path, source, lstat, parents)
        except (OSError, ValueError) as exc:
            errors.append(_error(path, exc))
    _find_links(names, others, lstat, parents, errors)
    return list(names.values()), errors


def _wal_state(wal_path: str, lstat: StatFn, errors: list[ErrorRow]) -> tuple[str, int]:
    try:
        info = lstat(wal_path)
    except FileNotFoundError:
        return "absent", 0
    except OSError as exc:
        errors.append(_error(wal_path, exc))
        return "unknown", 0
    if not stat.S_ISREG(info.st_mode):
        errors.append({"path": _show(wal_path), "error": "WAL path is not a regular file"})
        return "unknown", 0
    return ("nonempty" if info.st_size else "empty"), info.st_size


def _link_row(names: Sequence[Name], lstat: StatFn, errors: list[ErrorRow]) -> dict[str, Any]:
    resolved = min(name.resolved for name in names)
    state, size = _wal_state(resolved + WAL_SUFFIX, lstat, errors)
    return {
        "path": _show(resolved), "named_by": sorted({_show(name.path) for name in names}),
        "sources": sorted({name.source for name in names}),
        "wal_path": _show(resolved + WAL_SUFFIX), "wal_state": state, "wal_bytes": size,
    }


def _group(members: Sequence[Name], lstat: StatFn, errors: list[ErrorRow]) -> dict[str, Any] | None:
    links: dict[EntryKey, list[Name]] = {}
    for name in members:
        links.setdefault(name.entry, []).append(name)
    nlink = max(name.nlink for name in members)
    unseen = max(nlink - len(links), 0)
    if len(members) == 1 and not unseen:
        return None
    rows = [_link_row(group, lstat, errors) for group in links.values()]
    rows.sort(key=lambda row: row["path"])
    split = len(rows) > 1
    nonempty = any(row["wal_state"] == "nonempty" for row in rows)
    return {
        "device": members[0].identity[0], "inode": members[0].identity[1], "nlink": nlink,
        "unseen_links": unseen,
        "verdict": "split-wal" if split else "shared-wal" if len(members) > 1 else "single-link",
        "risk": ("nonempty-wal" if nonempty else "latent") if split else "none", "links": rows,
    }


def build_report(
    names: Sequence[Name], errors: Sequence[ErrorRow], roots: Sequence[str], allow_unseen_links: bool = False, lstat: StatFn = os.lstat,
) -> dict[str, Any]:
    problems = list(errors)
    by_inode: dict[Identity, list[Name]] = {}
    for name in names:
        by_inode.setdefault(name.identity, []).append(name)
    found = (_group(members, lstat, problems) for members in by_inode.values())
    groups = sorted((group for group in found if group), key=lambda group: group["links"][0]["path"])
    split = sum(group["verdict"] == "split-wal" for group in groups)
    unseen = sum(group["unseen_links"] > 0 for group in groups)
    unique = sorted({(row["path"], row["error"]) for row in problems})
    assert split <= len(groups) <= len(by_inode) <= len(names)
    return {
        "schema": SCHEMA, "ok": not split and not unique and (allow_unseen_links or not unseen),
        "roots": sorted({_show(root) for root in roots}),
        "stores_checked": len(by_inode), "paths_checked": len(names), "split_wal_groups": split,
        "shared_wal_groups": sum(group["verdict"] == "shared-wal" for group in groups),
        "unseen_link_stores": unseen, "unseen_links_allowed": allow_unseen_links,
        "error_count": len(unique), "groups": groups,
        "errors": [{"path": path, "error": reason} for path, reason in unique],
    }


def inspect_stores(
    roots: Sequence[str], options: Options = DEFAULTS, *, allow_unseen_links: bool = False, lstat: StatFn = os.lstat,
) -> dict[str, Any]:
    names, errors = collect(roots, options, lstat)
    return build_report(names, errors, roots, allow_unseen_links, lstat)


def format_text(report: dict[str, Any]) -> str:
    keys = ("stores_checked", "paths_checked", "split_wal_groups", "shared_wal_groups", "unseen_link_stores", "error_count")
    lines = [" ".join([f"ok={str(report['ok']).lower()}", *(f"{key}={report[key]}" for key in keys)])]
    for group in report["groups"]:
        lines.append(f"{group['verdict']} device={group['device']} inode={group['inode']} "
                     f"nlink={group['nlink']} unseen_links={group['unseen_links']} risk={group['risk']}")
        lines.extend(
            f"  link={json.dumps(link['path'])} wal={json.dumps(link['wal_path'])} "
            f"wal_state={link['wal_state']} wal_bytes={link['wal_bytes']} sources={','.join(link['sources'])} "
            f"named_by={','.join(json.dumps(path) for path in link['named_by'])}"
            for link in group["links"]
        )
    lines.extend(f"error path={json.dumps(row['path'])} reason={json.dumps(row['error'])}"
                 for row in report["errors"])
    return "\n".join(lines) + "\n"


def _output_path(raw: Path, names: Sequence[Name]) -> Path:
    if not raw.name or raw.name == "..":
        raise ValueError("--out requires a filename in an existing directory")
    target = os.path.join(os.path.realpath(raw.parent, strict=True), raw.name)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise ValueError("--out can replace only a regular file")
    for name in names:
        same_inode = info is not None and (info.st_dev, info.st_ino) == name.identity
        sidecar = target.startswith(name.resolved) and target[len(name.resolved):] in ("", *SIDECARS)
        if same_inode or sidecar:
            raise ValueError("--out cannot replace a store, a store alias or a store sidecar")
    return Path(target)


def _write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        roots = [os.fspath(path) for path in args.paths]
        options = Options(tuple(args.suffix or DEFAULTS.suffixes), args.max_depth, args.max_entries)
        names, errors = collect(roots, options)
        output = None if args.out is None else _output_path(args.out, names)
        report = build_report(names, errors, roots, args.allow_unseen_links)
        rendered = canon(report) + "\n" if args.json else format_text(report)
        if output is not None:
            _write(output, rendered)
        sys.stdout.write(rendered)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_call(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


@contextmanager
def _dst_no_open(tree: Path) -> Iterator[None]:
    prefix = str(tree) + os.sep

    def checked(real: Callable[..., Any]) -> Callable[..., Any]:
        def call(target: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(target, (str, bytes, os.PathLike)):
                assert not os.fsdecode(target).startswith(prefix), f"scan opened {target!r}"
            return real(target, *args, **kwargs)

        return call

    refused = AssertionError("scan opened a database connection")
    with (
        patch.object(os, "open", checked(os.open)), patch.object(io, "open", checked(io.open)),
        patch("builtins.open", checked(open)), patch.object(sqlite3, "connect", side_effect=refused),
    ):
        yield


def _dst_snapshot(tree: Path) -> dict[str, tuple[int, ...]]:
    infos = {str(path): path.lstat() for path in sorted(tree.rglob("*"))}
    assert 0 < len(infos) <= 512
    return {path: (info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns) for path, info in infos.items()}


def _dst_fixture(tree: Path, outside: Path) -> sqlite3.Connection:
    main_dir, backup = tree / "main", tree / "backup"
    for directory in (main_dir, backup, outside):
        directory.mkdir(parents=True)
    store = main_dir / "store.db"
    conn = sqlite3.connect(store)
    conn.executescript("PRAGMA journal_mode=WAL; CREATE TABLE runs(run_key TEXT PRIMARY KEY); INSERT INTO runs VALUES ('dst')")
    (backup / "alias.db").hardlink_to(store)
    (main_dir / "latest.db").symlink_to(store)
    for name in ("cold.sqlite", "lonely.db", "plain.sqlite3"):
        (main_dir / name).write_bytes(b"opaque " + name.encode())
    (backup / "cold.bak").hardlink_to(main_dir / "cold.sqlite")
    (outside / "escape.db").hardlink_to(main_dir / "lonely.db")
    (backup / "view.sqlite3").symlink_to(main_dir / "plain.sqlite3")
    return conn


def _dst_groups(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    groups = {Path(group["links"][-1]["path"]).name: group for group in report["groups"]}
    assert len(groups) == len(report["groups"])
    return groups


def _dst_scan(tree: Path) -> None:
    main_dir, backup = tree / "main", tree / "backup"
    try:
        os.open(str(main_dir / "store.db"), os.O_RDONLY)
        raise RuntimeError("the open guard must refuse store paths")
    except AssertionError as exc:
        assert "scan opened" in str(exc)
    report = inspect_stores([str(tree)])
    assert not report["ok"] and not report["errors"] and report["schema"] == SCHEMA
    counts = (report["stores_checked"], report["paths_checked"], report["split_wal_groups"], report["shared_wal_groups"])
    assert counts == (4, 8, 2, 1)
    assert report["unseen_link_stores"] == 1 and report["roots"] == [str(tree)]
    groups = _dst_groups(report)
    assert sorted(groups) == ["cold.sqlite", "lonely.db", "plain.sqlite3", "store.db"]
    live = groups["store.db"]
    assert (live["verdict"], live["risk"], live["nlink"], live["unseen_links"]) == ("split-wal", "nonempty-wal", 2, 0)
    alias, store = live["links"]
    assert alias["path"] == str(backup / "alias.db") and alias["wal_state"] == "absent"
    assert alias["wal_path"] == str(backup / "alias.db-wal") and alias["wal_bytes"] == 0
    assert store["wal_path"] == str(main_dir / "store.db-wal") != alias["wal_path"]
    assert store["wal_state"] == "nonempty" and store["wal_bytes"] > 0
    assert store["named_by"] == [str(main_dir / "latest.db"), str(main_dir / "store.db")]
    cold, lonely, plain = groups["cold.sqlite"], groups["lonely.db"], groups["plain.sqlite3"]
    assert (cold["verdict"], cold["risk"]) == ("split-wal", "latent")
    assert [link["sources"] for link in cold["links"]] == [["link"], ["suffix"]]
    assert (lonely["verdict"], lonely["unseen_links"], lonely["risk"]) == ("single-link", 1, "none")
    assert (plain["verdict"], plain["unseen_links"], len(plain["links"])) == ("shared-wal", 0, 1)
    assert plain["links"][0]["named_by"] == [str(backup / "view.sqlite3"), str(main_dir / "plain.sqlite3")]
    allowed = inspect_stores([str(tree)], allow_unseen_links=True)
    assert not allowed["ok"] and allowed["groups"] == report["groups"]
    overlap = inspect_stores([str(tree), str(main_dir), str(tree)])
    assert canon(overlap["groups"]) == canon(report["groups"])


def _dst_lstat(faults: dict[str, OSError | os.stat_result]) -> StatFn:
    def lstat(path: str) -> os.stat_result:
        fault = faults.get(path)
        if isinstance(fault, OSError):
            raise fault
        return os.lstat(path) if fault is None else fault

    return lstat


def _dst_faults(tree: Path) -> None:
    main_dir, backup = tree / "main", tree / "backup"
    alias, wal = str(backup / "alias.db"), str(main_dir / "store.db-wal")
    fault: OSError = PermissionError(errno.EACCES, "injected denial")
    denied = inspect_stores([str(tree)], lstat=_dst_lstat({alias: fault}))
    assert denied["errors"] == [{"path": alias, "error": "injected denial"}] and not denied["ok"]
    hidden = _dst_groups(denied)["store.db"]
    assert (hidden["verdict"], hidden["unseen_links"]) == ("shared-wal", 1)
    assert denied["split_wal_groups"] == 1 and "cold.sqlite" in _dst_groups(denied)
    fault = FileNotFoundError(errno.ENOENT, "injected vanish")
    vanished = inspect_stores([str(tree)], lstat=_dst_lstat({str(backup / "cold.bak"): fault}))
    cold = _dst_groups(vanished)["cold.sqlite"]
    assert (cold["verdict"], cold["unseen_links"]) == ("single-link", 1)
    assert not vanished["errors"] and vanished["split_wal_groups"] == 1
    fault = PermissionError(errno.EACCES, "injected wal denial")
    blind = inspect_stores([str(tree)], lstat=_dst_lstat({wal: fault}))
    row = _dst_groups(blind)["store.db"]
    assert (row["risk"], row["links"][1]["wal_state"]) == ("latent", "unknown")
    assert blind["errors"] == [{"path": wal, "error": "injected wal denial"}]
    assert blind["split_wal_groups"] == 2 and blind["error_count"] == 1
    pair = [str(main_dir / "lonely.db"), str(main_dir / "plain.sqlite3")]
    fake = [os.stat_result((stat.S_IFREG | 0o644, 99, device, 1, 0, 0, 0, 0, 0, 0)) for device in (1, 2)]
    apart = inspect_stores(pair, lstat=_dst_lstat(dict(zip(pair, fake, strict=True))))
    assert apart["ok"] and apart["stores_checked"] == 2 and not apart["groups"]
    same = inspect_stores(pair, lstat=_dst_lstat(dict.fromkeys(pair, fake[0])))
    assert not same["ok"] and same["stores_checked"] == 1 and same["split_wal_groups"] == 1
    assert (same["groups"][0]["unseen_links"], same["groups"][0]["risk"]) == (0, "latent")
    scandir = os.scandir

    def refuse(path: str) -> Any:
        if path == str(backup):
            raise PermissionError(errno.EACCES, "injected scan denial")
        return scandir(path)

    with patch.object(os, "scandir", refuse):
        code, text, errors = _dst_call([str(tree), "--json", "--strict"])
    assert code == 1 and not errors and json.loads(text)["errors"] == [{"path": str(backup), "error": "injected scan denial"}]


def _dst_cli(tree: Path, work: Path) -> None:
    code, text, errors = _dst_call(["--help"])
    assert code == 0 and "--allow-unseen-links" in text and "--strict" in text and not errors
    target = work / "report.json"
    code, text, errors = _dst_call([str(tree), "--json", "--strict", "--out", str(target)])
    report = json.loads(text)
    assert code == 1 and not errors and text == canon(report) + "\n" == target.read_text(encoding="utf-8")
    assert report == inspect_stores([str(tree)])
    assert _dst_call([str(tree), "--json"]) == (0, text, "")
    code, plain, errors = _dst_call([str(tree), "--out", str(target)])
    assert code == 0 and not errors and plain == target.read_text(encoding="utf-8")
    assert plain == format_text(report) and plain.startswith("ok=false stores_checked=4 ")
    assert plain.count("\nsplit-wal ") == 2 and " risk=nonempty-wal\n" in plain
    lonely = str(tree / "main" / "lonely.db")
    assert _dst_call([lonely, "--strict"])[0] == 1
    code, text, errors = _dst_call([lonely, "--strict", "--json", "--allow-unseen-links"])
    assert code == 0 and not errors and json.loads(text)["ok"] and json.loads(text)["unseen_link_stores"] == 1
    code, text, errors = _dst_call([str(tree), "--suffix", ".bak", "--json", "--strict"])
    only = json.loads(text)
    assert code == 1 and (only["paths_checked"], only["split_wal_groups"]) == (2, 1)
    assert [link["sources"] for link in only["groups"][0]["links"]] == [["suffix"], ["link"]]
    code, text, errors = _dst_call([str(tree / "main" / "plain.sqlite3"), "--strict"])
    assert code == 0 and text.startswith("ok=true stores_checked=1 ") and not errors
    store = str(tree / "main" / "store.db")
    for usage in (
        [], [str(tree / "missing")], [str(tree), "--suffix", "db"], [str(tree), "--max-entries", "0"],
        [str(tree), "--max-entries", "2"], [str(tree), "--max-depth", "0"],
        [str(tree), "--max-depth", "-1"], [str(tree), "--max-depth", "x"], [str(tree), "--out", store],
        [str(tree), "--out", str(tree / "backup" / "alias.db")],
        [str(tree), "--out", str(tree / "main" / "latest.db")],
        [str(tree), "--out", store + "-wal"], [str(tree), "--out", store + "-journal"],
        [lonely, "--out", str(work / "outside" / "escape.db")],
        [str(tree), "--out", str(work)], [str(tree), "--out", str(work / "missing" / "report")],
    ):
        code, text, errors = _dst_call(usage)
        assert code == 2 and not text and "error:" in errors and "Traceback" not in errors, usage


def _dst_broken(work: Path, tree: Path) -> None:
    broken = work / "broken"
    broken.mkdir()
    (broken / "ghost.db").symlink_to(broken / "missing.db")
    (broken / "loop.db").symlink_to(broken / "loop.db")
    (broken / "dir.db").symlink_to(tree, target_is_directory=True)
    report = inspect_stores([str(broken)])
    assert not report["ok"] and report["stores_checked"] == 0 and not report["groups"]
    assert [Path(row["path"]).name for row in report["errors"]] == ["dir.db", "ghost.db", "loop.db"]
    assert report["errors"][0]["error"] == "not a regular file"
    code, text, errors = _dst_call([str(broken / "ghost.db"), "--strict"])
    assert code == 1 and "error path=" in text and not errors


def _dst_seeded(work: Path, seed: int) -> None:
    rng = random.Random(seed)
    tree, outside = work / f"seed-{seed}" / "scan", work / f"seed-{seed}" / "outside"
    dirs = [tree / f"d{index}" for index in range(3)]
    for directory in (*dirs, outside):
        directory.mkdir(parents=True)
    expected: dict[str, tuple[str, int, str, int]] = {}
    for index in range(rng.randrange(4, 9)):
        links = [rng.choice(dirs) / f"store{index}.db"]
        links[0].write_bytes(b"opaque %d" % index)
        for extra in range(rng.randrange(3)):
            suffix = rng.choice((".db", ".sqlite", ".bak"))
            links.append(rng.choice(dirs) / f"store{index}-link{extra}{suffix}")
            links[-1].hardlink_to(links[0])
        unseen = rng.randrange(2)
        if unseen:
            (outside / f"store{index}.db").hardlink_to(links[0])
        symlink = rng.random() < 0.5
        if symlink:
            (rng.choice(dirs) / f"store{index}-sym.db").symlink_to(rng.choice(links))
        sizes = [rng.randrange(-1, 2) for _ in links]
        for link, size in zip(links, sizes, strict=True):
            if size >= 0:
                Path(str(link) + WAL_SUFFIX).write_bytes(b"w" * size)
        split = len(links) > 1
        verdict = "split-wal" if split else "shared-wal" if symlink else "single-link"
        risk = ("nonempty-wal" if 1 in sizes else "latent") if split else "none"
        if split or symlink or unseen:
            expected[str(min(links))] = (verdict, unseen, risk, len(links))
    report = inspect_stores([str(tree)])
    actual = {
        group["links"][0]["path"]: (group["verdict"], group["unseen_links"], group["risk"], len(group["links"]))
        for group in report["groups"]
    }
    assert actual == expected, (seed, actual, expected)
    clean = all(row[0] != "split-wal" for row in expected.values())
    assert not report["errors"] and report["ok"] == (clean and not any(row[1] for row in expected.values()))
    assert inspect_stores([str(tree)], allow_unseen_links=True)["ok"] == clean
    shuffled = [str(directory) for directory in dirs]
    rng.shuffle(shuffled)
    assert inspect_stores(shuffled)["groups"] == report["groups"]
    assert canon(inspect_stores([str(tree)])) == canon(report)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-hardlink-alias-", dir=root) as raw:
        work = Path(raw).resolve()
        tree = work / "stores"
        with closing(_dst_fixture(tree, work / "outside")):
            before = _dst_snapshot(tree)
            with _dst_no_open(tree):
                _dst_scan(tree)
                _dst_faults(tree)
                _dst_cli(tree, work)
            assert _dst_snapshot(tree) == before
        _dst_broken(work, tree)
        assert 0 < len(DST_SEEDS) <= 16
        for seed in DST_SEEDS:
            _dst_seeded(work, seed)


if __name__ == "__main__":
    raise SystemExit(main())
