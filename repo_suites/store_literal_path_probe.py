from __future__ import annotations

import argparse
import hashlib
import json
import random
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch
from urllib.parse import unquote

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_NAMES = 32
MAX_NAME_BYTES = 128
MAX_SEGMENTS = 16
MAX_ROWS = 8
MAX_FILES = 512
MAX_SEED = 2**32 - 1
DEFAULT_SEED = 0
SURFACES = ("readonly", "query", "search")
STATUSES = ("ok", "decoy_read", "foreign_read", "empty", "open_error")
DEFAULT_NAMES = (
    "runs#shard.db",
    "runs?shard.db",
    "runs%2Fshard.db",
    "runs%2Fa#b?c.db",
    "store.db?mode=rw",
    "seat 1%2fwal#2.db",
)
RUN_SQL = "SELECT run_id FROM runs ORDER BY run_key"
SEARCH_TERM = "literalprobe"
DST_SEEDS = (3, 11, 29, 101, 2026)
DST_FAULTS = ("none", "naive_uri", "raise", "swap", "write", "empty")
DST_EXPECTED = {
    "none": ("ok", False),
    "raise": ("open_error", False),
    "swap": ("foreign_read", False),
    "write": ("ok", True),
    "empty": ("empty", False),
}


class Case(NamedTuple):
    key: str
    name: str
    run_id: str
    decoys: dict[str, tuple[str, str]]


def _seed(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [0, {MAX_SEED}]") from exc
    if not 0 <= value <= MAX_SEED:
        raise argparse.ArgumentTypeError(f"must be an integer in [0, {MAX_SEED}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_literal_path_probe",
        description=(
            "Plant read-only stores whose filenames contain #, ? or %2F next to decoy stores "
            "at the paths a naive URI would open, each with a distinct run ID, then check that "
            "every store lookup reads the literal file without writing to disk."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument(
        "--name", dest="names", action="append", metavar="FILENAME",
        help="literal store filename to probe (repeatable; default: built-in set)",
    )
    parser.add_argument(
        "--surface", dest="surfaces", action="append", choices=SURFACES,
        help="lookup surface to probe (repeatable; default: all)",
    )
    parser.add_argument("--seed", type=_seed, default=DEFAULT_SEED, help="seed for run IDs")
    parser.add_argument(
        "--root", type=Path, help="existing directory for the probe workspace (default: system temp)",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when any lookup fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _check_rel(rel: str) -> None:
    segments = rel.split("/")
    if len(segments) > MAX_SEGMENTS or any(part in ("", ".", "..") or "\0" in part for part in segments):
        raise ValueError(f"decoded path escapes the store directory: {rel!r}")


def _check_layout(name: str, rels: Sequence[str]) -> None:
    files = {name, *rels}
    assert len(files) == len(rels) + 1
    for rel in files:
        segments = rel.split("/")
        parents = {"/".join(segments[:index]) for index in range(1, len(segments))}
        if parents & files:
            raise ValueError(f"decoy paths of {name!r} collide: {rel!r}")


def decoy_paths(name: str) -> dict[str, str]:
    if not 0 < len(name.encode("utf-8")) <= MAX_NAME_BYTES:
        raise ValueError(f"name must have 1 to {MAX_NAME_BYTES} bytes: {name!r}")
    if "/" in name or "\0" in name or name in (".", ".."):
        raise ValueError(f"name must be one literal filename: {name!r}")
    if not ("#" in name or "?" in name or "%2F" in name.upper()):
        raise ValueError(f"name must contain #, ? or %2F: {name!r}")
    cut = min((name.index(mark) for mark in "#?" if mark in name), default=len(name))
    prefix = name[:cut]
    try:
        candidates = (
            ("prefix", prefix),
            ("decoded", unquote(name, errors="strict")),
            ("prefix_decoded", unquote(prefix, errors="strict")),
        )
    except UnicodeDecodeError as exc:
        raise ValueError(f"name does not percent-decode to UTF-8: {name!r}") from exc
    decoys: dict[str, str] = {}
    for kind, rel in candidates:
        if rel and rel != name and rel not in decoys.values():
            _check_rel(rel)
            decoys[kind] = rel
    _check_layout(name, tuple(decoys.values()))
    return decoys


def _run_id(seed: int, index: int, role: str) -> str:
    digest = hashlib.sha256(f"{seed}|{index}|{role}".encode()).hexdigest()
    return f"run-{digest[:16]}"


def _create_db(path: Path, run_id: str) -> None:
    assert path.is_absolute() and not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        store._init_db(conn)
        conn.execute(
            "INSERT INTO runs(run_key,label,run_id,task,mode) VALUES (?,?,?,?,?)",
            (run_id, run_id, run_id, "store-literal-path-probe", "probe"),
        )
        conn.execute(
            "INSERT INTO records_fts(run_key,label,at,kind,seat,content) VALUES (?,?,?,?,?,?)",
            (run_id, run_id, "0", "probe", "probe", f"{SEARCH_TERM} {run_id}"),
        )
        conn.commit()


def plant(workspace: Path, names: Sequence[str], seed: int) -> list[Case]:
    assert workspace.is_dir() and 0 < len(names) <= MAX_NAMES
    if len(set(names)) != len(names):
        raise ValueError("duplicate --name")
    layouts = [decoy_paths(name) for name in names]
    cases: list[Case] = []
    for index, (name, layout) in enumerate(zip(names, layouts, strict=True)):
        key = f"c{index:02d}"
        decoys = {kind: (rel, _run_id(seed, index, kind)) for kind, rel in layout.items()}
        case = Case(key, name, _run_id(seed, index, "target"), decoys)
        _create_db(workspace / key / name, case.run_id)
        for rel, run_id in decoys.values():
            _create_db(workspace / key / rel, run_id)
        cases.append(case)
    run_ids = [case.run_id for case in cases] + [d[1] for case in cases for d in case.decoys.values()]
    assert len(set(run_ids)) == len(run_ids)
    return cases


def fingerprint(directory: Path) -> dict[str, str]:
    assert directory.is_dir()
    result: dict[str, str] = {}
    for count, path in enumerate(sorted(directory.rglob("*"))):
        if count >= MAX_FILES:
            raise ValueError(f"probe workspace holds more than {MAX_FILES} entries")
        rel = path.relative_to(directory).as_posix()
        result[rel] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
    return result


def _read_ids(surface: str, path: Path) -> list[str]:
    assert surface in SURFACES
    if surface == "readonly":
        with closing(store._readonly(path)) as conn:
            rows = conn.execute(RUN_SQL).fetchmany(MAX_ROWS)
        return [str(row[0]) for row in rows]
    if surface == "query":
        return [str(row[0]) for row in store.query_sql(path, RUN_SQL, MAX_ROWS)["rows"]]
    return [str(row["label"]) for row in store.search_traces(path, SEARCH_TERM, MAX_ROWS)]


def _classify(ids: Sequence[str], case: Case) -> tuple[str, list[str]]:
    by_id = {run_id: kind for kind, (_, run_id) in case.decoys.items()}
    if list(ids) == [case.run_id]:
        return "ok", []
    if not ids:
        return "empty", []
    if all(run_id in by_id for run_id in ids):
        return "decoy_read", sorted({by_id[run_id] for run_id in ids})
    return "foreign_read", []


def _lookup(workspace: Path, case: Case, surface: str) -> dict[str, Any]:
    before = fingerprint(workspace)
    error: str | None = None
    ids: list[str] = []
    try:
        ids = _read_ids(surface, workspace / case.key / case.name)
    except (sqlite3.Error, OSError, ValueError) as exc:
        error = type(exc).__name__
    status, kinds = ("open_error", []) if error else _classify(ids, case)
    assert status in STATUSES and len(ids) <= MAX_ROWS
    return {
        "surface": surface,
        "status": status,
        "run_ids": ids,
        "decoy_kinds": kinds,
        "error": error,
        "mutated": fingerprint(workspace) != before,
    }


def build_report(
    workspace: Path, names: Sequence[str], seed: int, surfaces: Sequence[str]
) -> dict[str, Any]:
    assert isinstance(workspace, Path) and 0 <= seed <= MAX_SEED
    assert 0 < len(surfaces) <= len(SURFACES) and set(surfaces) <= set(SURFACES)
    cases = plant(workspace, names, seed)
    rows: list[dict[str, Any]] = []
    for case in cases:
        lookups = [_lookup(workspace, case, surface) for surface in surfaces]
        rows.append({
            "case": case.key,
            "name": case.name,
            "target_run_id": case.run_id,
            "decoys": {kind: {"path": rel, "run_id": run_id} for kind, (rel, run_id) in case.decoys.items()},
            "lookups": lookups,
        })
    findings = sum(row["status"] != "ok" or row["mutated"] for case in rows for row in case["lookups"])
    assert 0 <= findings <= len(cases) * len(surfaces)
    return {
        "schema": SCHEMA,
        "seed": seed,
        "surfaces": list(surfaces),
        "cases": rows,
        "finding_count": findings,
        "ok": findings == 0,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Store literal path probe: cases={len(report['cases'])} seed={report['seed']} "
        f"findings={report['finding_count']} {verdict}"
    ]
    for case in report["cases"]:
        decoys = ",".join(f"{kind}={ascii(row['path'])}" for kind, row in case["decoys"].items()) or "-"
        lines.append(f"{case['case']} name={ascii(case['name'])} target={case['target_run_id']} decoys={decoys}")
        for row in case["lookups"]:
            lines.append(
                f"  {row['surface']}: {row['status']} run_ids={','.join(row['run_ids']) or '-'} "
                f"decoy={','.join(row['decoy_kinds']) or '-'} error={row['error'] or '-'} "
                f"mutated={row['mutated']}"
            )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace) -> int:
    names = tuple(args.names or DEFAULT_NAMES)
    surfaces = tuple(dict.fromkeys(args.surfaces or SURFACES))
    if not 0 < len(names) <= MAX_NAMES:
        raise ValueError(f"expected 1 to {MAX_NAMES} names, got {len(names)}")
    if args.root is not None and not args.root.is_dir():
        raise ValueError(f"not a directory: {args.root}")
    with tempfile.TemporaryDirectory(prefix="rs-store-literal-", dir=args.root) as raw:
        report = build_report(Path(raw), names, args.seed, surfaces)
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _naive_open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _bump_open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    conn.execute(f"PRAGMA user_version={int(version) + 1}")
    return conn


def _empty_open(path: Path) -> sqlite3.Connection:
    assert path.name
    conn = sqlite3.connect(":memory:")
    store._init_db(conn)
    return conn


def _fault_opener(plan: Mapping[str, str], swaps: Mapping[str, Path]) -> Callable[[Path], sqlite3.Connection]:
    original = store._readonly

    def opener(path: Path) -> sqlite3.Connection:
        fault = plan[path.parent.name]
        if fault == "naive_uri":
            return _naive_open(path)
        if fault == "raise":
            raise sqlite3.OperationalError("injected open failure")
        if fault == "swap":
            return original(swaps[path.parent.name])
        if fault == "write":
            return _bump_open(path)
        if fault == "empty":
            return _empty_open(path)
        assert fault == "none"
        return original(path)

    return opener


def _check_fault_row(fault: str, case: Mapping[str, Any], row: Mapping[str, Any]) -> None:
    if fault == "naive_uri":
        assert row["status"] in ("decoy_read", "open_error") and not row["mutated"], (case, row)
        assert row["status"] == "decoy_read" or case["name"] == "store.db?mode=rw", (case, row)
        return
    assert (row["status"], row["mutated"]) == DST_EXPECTED[fault], (fault, case, row)
    if fault == "swap":
        assert row["run_ids"] and row["run_ids"] != [case["target_run_id"]]


def _dst_faults(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    plan = {f"c{index:02d}": rng.choice(DST_FAULTS) for index in range(len(DEFAULT_NAMES))}
    keys = sorted(plan)
    workspace = root / f"faults-{seed}"
    workspace.mkdir()
    swaps = {
        key: workspace / keys[(index + 1) % len(keys)] / DEFAULT_NAMES[(index + 1) % len(keys)]
        for index, key in enumerate(keys)
    }
    with patch.object(store, "_readonly", _fault_opener(plan, swaps)):
        report = build_report(workspace, DEFAULT_NAMES, seed, SURFACES)
    for case in report["cases"]:
        for row in case["lookups"]:
            _check_fault_row(plan[case["case"]], case, row)
    expected = sum(len(SURFACES) for key in keys if plan[key] != "none")
    assert report["finding_count"] == expected and report["ok"] == (expected == 0)


def _fresh_report(path: Path, names: Sequence[str], seed: int, surfaces: Sequence[str]) -> dict[str, Any]:
    path.mkdir()
    return build_report(path, names, seed, surfaces)


def _dst_happy(root: Path) -> None:
    first = _fresh_report(root / "happy-a", DEFAULT_NAMES, 7, SURFACES)
    second = _fresh_report(root / "happy-b", DEFAULT_NAMES, 7, SURFACES)
    assert first["ok"] and first["finding_count"] == 0 and canon(first) == canon(second)
    assert all(row["status"] == "ok" for case in first["cases"] for row in case["lookups"])
    assert {case["decoys"].get("prefix", {}).get("path") for case in first["cases"][:2]} == {"runs"}
    assert first["cases"][2]["decoys"]["decoded"]["path"] == "runs/shard.db"
    other = _fresh_report(root / "happy-c", DEFAULT_NAMES[:1], 8, ("query",))
    assert other["cases"][0]["target_run_id"] != first["cases"][0]["target_run_id"]
    with patch.object(store, "_readonly", _naive_open):
        naive = _fresh_report(root / "naive", DEFAULT_NAMES, 7, SURFACES)
    kinds = [case["lookups"][0]["decoy_kinds"] for case in naive["cases"]]
    assert kinds[0] == kinds[1] == ["prefix"] and kinds[2] == ["decoded"]
    assert kinds[3] == kinds[5] == ["prefix_decoded"] and not naive["ok"]


def _dst_names() -> None:
    assert decoy_paths("a#b") == {"prefix": "a"}
    assert decoy_paths("x%2Fy") == {"decoded": "x/y"}
    for bad in ("plain.db", "a/b#c", "", "%2E%2E%2Fescape#x", "%2Fabs#x", "a%2Fb%2Fc%2F#d", "%FF%2F#x", "x" * 200 + "#"):
        try:
            decoy_paths(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--surface" in output and "--strict" in output and errors == ""
    for argv in (("--name", "plain.db"), ("--seed", "-1"), ("--surface", "nope"),
                 ("--root", str(root / "missing")), ("--name", "a#b", "--name", "a#b")):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    base = ("--json", "--strict", "--seed", "5", "--root", str(root))
    code, output, errors = _capture(lambda: main(base))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = root / "nested" / "probe.json"
    code, output, errors = _capture(lambda: main((*base, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert json.loads(target.read_text(encoding="utf-8")) == report
    with patch.object(store, "_readonly", _naive_open):
        code, output, _ = _capture(lambda: main(base))
        assert code == 1 and not json.loads(output)["ok"]
        code, output, _ = _capture(lambda: main(("--name", "runs#x.db", "--surface", "search")))
    assert code == 0 and "FAIL" in output and "decoy=prefix" in output
    assert sorted(path.name for path in root.iterdir()) == ["nested"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-store-literal-dst-", dir=root) as raw:
        workspace = Path(raw)
        _dst_names()
        _dst_happy(workspace)
        for seed in DST_SEEDS:
            _dst_faults(workspace, seed)
        cli_root = workspace / "cli"
        cli_root.mkdir()
        _dst_cli(cli_root)
    args = build_parser().parse_args(())
    assert args.names is None and args.surfaces is None and args.root is None
    assert args.seed == DEFAULT_SEED and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
