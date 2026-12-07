from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
DEFAULT_LIMIT = 100_000
MAX_LIMIT = 1_000_000
DEFAULT_MAX_FINDINGS = 50
MAX_FINDINGS = 10_000
MAX_CUTOFFS = 4_096
ORDERS = ("forward", "reverse")
SIDECARS = ("", "-journal", "-wal", "-shm")
DST_SEEDS = (3, 11, 29, 47)
LISTING_ORDER = "ORDER BY ingested_at DESC, rowid DESC"
_SELECT_SOURCE = f"SELECT {','.join(store._RUN_FIELDS)} FROM runs ORDER BY rowid LIMIT ?"
_LISTING = f"SELECT run_key, run_id, label, ingested_at FROM runs {LISTING_ORDER} LIMIT ?"
_LATEST = f"SELECT run_key, run_id FROM runs WHERE label=? {LISTING_ORDER} LIMIT 1"
Run = dict[str, Any]
Hook = Callable[[sqlite3.Connection, str], None]


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_tied_timestamps",
        description="Load the runs of a store into two scratch stores in opposite insertion orders, list both "
        "with the store listing order (ingested_at DESC, rowid DESC), and flag every listing cutoff and label "
        "whose newest run differs between the two stores because of tied timestamps.",
    )
    parser.add_argument("--db", required=True, type=Path, help="source run store; it is opened read-only")
    parser.add_argument(
        "--cutoff", action="append", type=_bounded_int(1, MAX_LIMIT),
        help="listing size to compare; repeat for several; the default checks every cutoff",
    )
    parser.add_argument("--limit", type=_bounded_int(1, MAX_LIMIT), default=DEFAULT_LIMIT,
                        help="maximum runs to read from the source; fail if exceeded")
    parser.add_argument("--max-findings", type=_bounded_int(0, MAX_FINDINGS), default=DEFAULT_MAX_FINDINGS,
                        help="maximum flagged cutoffs and labels to list; counts stay complete")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any cutoff or label is flagged")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _check_options(cutoffs: Sequence[int] | None, limit: int, max_findings: int) -> None:
    if type(limit) is not int or not 0 < limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    if type(max_findings) is not int or not 0 <= max_findings <= MAX_FINDINGS:
        raise ValueError(f"max findings must be an integer from 0 to {MAX_FINDINGS}")
    if cutoffs is None:
        return
    if not 0 < len(cutoffs) <= MAX_CUTOFFS:
        raise ValueError(f"give from 1 to {MAX_CUTOFFS} cutoffs")
    if not all(type(value) is int and 0 < value <= MAX_LIMIT for value in cutoffs):
        raise ValueError(f"every cutoff must be an integer from 1 to {MAX_LIMIT}")


def _check_run(run: Mapping[str, Any]) -> None:
    stamp = run["ingested_at"]
    if not isinstance(run["run_key"], str):
        raise ValueError("source store holds a run key that is not text")
    if stamp is not None and (type(stamp) not in (int, float) or not math.isfinite(stamp)):
        raise ValueError(f"run {run['run_key']} has an ingested_at that is not a finite number")
    if run["label"] is not None and not isinstance(run["label"], str):
        raise ValueError(f"run {run['run_key']} has a label that is not text")
    if run["run_id"] is not None and not isinstance(run["run_id"], (str, int)):
        raise ValueError(f"run {run['run_key']} has a run id that is not text or an integer")


def _read_source(db: Path, limit: int) -> list[Run]:
    if not db.is_file():
        raise ValueError(f"source store does not exist: {db}")
    with closing(store._readonly(db)) as conn:
        try:
            version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if version != (str(store.SCHEMA_VERSION),):
                raise ValueError("source store has an unsupported schema version")
            rows = conn.execute(_SELECT_SOURCE, (limit + 1,)).fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"source store is not readable: {exc}") from exc
    if len(rows) > limit:
        raise ValueError(f"source store holds more than {limit} runs")
    runs = [dict(zip(store._RUN_FIELDS, row, strict=True)) for row in rows]
    for run in runs:
        _check_run(run)
    assert len({run["run_key"] for run in runs}) == len(runs)
    return runs


def _load(path: Path, runs: Sequence[Run], name: str, hook: Hook | None) -> None:
    assert name in ORDERS and not path.exists()
    with closing(sqlite3.connect(path)) as conn:
        store._init_db(conn)
        if hook is not None:
            hook(conn, name)
        with conn:
            conn.executemany(store._UPSERT_RUN, runs)


def _listing(path: Path, count: int) -> tuple[list[Run], dict[str, Run]]:
    with closing(store._readonly(path)) as conn:
        rows = conn.execute(_LISTING, (count + 1,)).fetchall()
        labels = sorted({label for _, _, label, _ in rows if isinstance(label, str)})
        latest = {label: conn.execute(_LATEST, (label,)).fetchone() for label in labels}
    listing = [
        {"run_key": key, "run_id": run_id, "label": label, "ingested_at": stamp}
        for key, run_id, label, stamp in rows
    ]
    return listing, {label: {"run_key": row[0], "run_id": row[1]} for label, row in latest.items()}


def _check_loaded(listing: Sequence[Run], runs: Sequence[Run], name: str) -> None:
    keys = [run["run_key"] for run in listing]
    if len(keys) != len(runs) or set(keys) != {run["run_key"] for run in runs}:
        raise ValueError(f"{name} store holds {len(keys)} runs after loading {len(runs)}")


def _identities(balance: Mapping[str, int], sign: int, ids: Mapping[str, Any]) -> list[Run]:
    assert sign in (1, -1)
    return [{"run_key": key, "run_id": ids[key]} for key in sorted(balance) if balance[key] == sign]


def _sweep(
    forward: Sequence[Run], reverse: Sequence[Run], cutoffs: frozenset[int] | None, max_findings: int
) -> tuple[int, int, list[Run]]:
    assert len(forward) == len(reverse) <= MAX_LIMIT
    ids = {run["run_key"]: run["run_id"] for run in forward}
    balance: dict[str, int] = {}
    checked = flagged = 0
    findings: list[Run] = []
    for index in range(len(forward)):
        assert forward[index]["ingested_at"] == reverse[index]["ingested_at"]
        for key, step in ((forward[index]["run_key"], 1), (reverse[index]["run_key"], -1)):
            value = balance.get(key, 0) + step
            if value:
                balance[key] = value
            else:
                balance.pop(key, None)
        cutoff = index + 1
        if cutoffs is not None and cutoff not in cutoffs:
            continue
        checked += 1
        if not balance:
            continue
        flagged += 1
        if len(findings) < max_findings:
            findings.append({
                "cutoff": cutoff, "tied_at": forward[index]["ingested_at"],
                "forward_only": _identities(balance, 1, ids), "reverse_only": _identities(balance, -1, ids),
            })
    assert not balance and flagged <= checked
    return checked, flagged, findings


def _tie_stats(listing: Sequence[Run]) -> dict[str, int]:
    sizes: list[int] = []
    for index, run in enumerate(listing):
        if index and listing[index - 1]["ingested_at"] == run["ingested_at"]:
            sizes[-1] += 1
        else:
            sizes.append(1)
    tied = [size for size in sizes if size > 1]
    assert sum(sizes) == len(listing)
    return {"tie_groups": len(tied), "tied_runs": sum(tied), "largest_tie": max(sizes, default=0)}


def _label_flags(latest: Mapping[str, Mapping[str, Run]]) -> list[Run]:
    forward, reverse = latest["forward"], latest["reverse"]
    assert forward.keys() == reverse.keys()
    return [
        {"label": label, "forward": forward[label], "reverse": reverse[label]}
        for label in sorted(forward)
        if forward[label]["run_key"] != reverse[label]["run_key"]
    ]


def _report(
    db: Path, listings: Mapping[str, list[Run]], latest: Mapping[str, Mapping[str, Run]],
    cutoffs: Sequence[int] | None, max_findings: int,
) -> dict[str, Any]:
    count = len(listings["forward"])
    wanted = None if cutoffs is None else frozenset(cutoffs)
    checked, flagged, findings = _sweep(listings["forward"], listings["reverse"], wanted, max_findings)
    labels = _label_flags(latest)
    past_end = 0 if wanted is None else sum(1 for value in wanted if value > count)
    assert checked + past_end == (count if wanted is None else len(wanted))
    return {
        "schema": SCHEMA, "source": str(db), "run_count": count, "label_count": len(latest["forward"]),
        **_tie_stats(listings["forward"]),
        "cutoffs_checked": checked, "cutoffs_past_end": past_end,
        "flagged_cutoff_count": flagged, "flagged_cutoffs": findings,
        "flagged_label_count": len(labels), "flagged_labels": labels[:max_findings],
        "truncated": flagged > len(findings) or len(labels) > max_findings,
        "ok": flagged == 0 and not labels,
    }


def check_store(
    db: Path, cutoffs: Sequence[int] | None = None, limit: int = DEFAULT_LIMIT,
    max_findings: int = DEFAULT_MAX_FINDINGS, *, work_root: Path | None = None, hook: Hook | None = None,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    _check_options(cutoffs, limit, max_findings)
    runs = _read_source(db, limit)
    listings: dict[str, list[Run]] = {}
    latest: dict[str, dict[str, Run]] = {}
    with tempfile.TemporaryDirectory(prefix="rs-store-tied-", dir=work_root) as raw:
        for name, order in zip(ORDERS, (runs, runs[::-1]), strict=True):
            path = Path(raw) / f"{name}.db"
            _load(path, order, name, hook)
            listings[name], latest[name] = _listing(path, len(runs))
            _check_loaded(listings[name], runs, name)
    return _report(db, listings, latest, cutoffs, max_findings)


def _identity_text(row: Mapping[str, Any]) -> str:
    return f"{row['run_key']}({row['run_id']})"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Store tied timestamps: {report['source']}",
        f"runs={report['run_count']} labels={report['label_count']} tie_groups={report['tie_groups']} "
        f"tied_runs={report['tied_runs']} largest_tie={report['largest_tie']}",
        f"cutoffs_checked={report['cutoffs_checked']} cutoffs_past_end={report['cutoffs_past_end']} "
        f"flagged_cutoffs={report['flagged_cutoff_count']} flagged_labels={report['flagged_label_count']} "
        f"ok={report['ok']}",
    ]
    for row in report["flagged_cutoffs"]:
        forward = ",".join(_identity_text(item) for item in row["forward_only"])
        reverse = ",".join(_identity_text(item) for item in row["reverse_only"])
        lines.append(f"FLAG cutoff={row['cutoff']} tied_at={row['tied_at']} forward_only={forward} reverse_only={reverse}")
    for row in report["flagged_labels"]:
        lines.append(
            f"FLAG label={row['label']} forward={_identity_text(row['forward'])} reverse={_identity_text(row['reverse'])}"
        )
    if report["truncated"]:
        lines.append("findings truncated; raise --max-findings")
    return "\n".join(lines)


def _protect_output(db: Path, output: Path) -> None:
    for suffix in SIDECARS:
        target = Path(str(db.resolve()) + suffix)
        if output.resolve() == target or (output.exists() and target.exists() and output.samefile(target)):
            raise ValueError("output cannot overwrite the source store or its sidecars")


def _main(argv: Sequence[str] | None, hook: Hook | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            _protect_output(args.db, args.out)
        report = check_store(args.db, args.cutoff, args.limit, args.max_findings, hook=hook)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _main(argv, None)


def _dst_capture(argv: Sequence[str], hook: Hook | None = None) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = _main(argv, hook)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_source(path: Path, rows: Sequence[tuple[str, Any, Any, Any]]) -> Path:
    blank = dict.fromkeys(store._RUN_FIELDS)
    runs = [
        {**blank, "run_key": key, "label": label, "run_id": run_id, "ingested_at": stamp}
        for key, label, run_id, stamp in rows
    ]
    with closing(sqlite3.connect(path)) as conn:
        store._init_db(conn)
        with conn:
            conn.executemany(store._UPSERT_RUN, runs)
    return path


def _dst_rows(rng: random.Random, count: int, stamps: Sequence[Any]) -> list[tuple[str, Any, Any, Any]]:
    assert 0 < count <= 64
    return [
        (f"run-{index:03d}", rng.choice(("alpha", "beta", "gamma", None)),
         rng.choice((None, f"id-{rng.randrange(10**6)}", rng.randrange(10**6))), rng.choice(stamps))
        for index in range(count)
    ]


def _dst_stamp_key(stamp: Any) -> tuple[bool, float]:
    return (stamp is None, 0.0 if stamp is None else -float(stamp))


def _dst_oracle(rows: Sequence[tuple[str, Any, Any, Any]]) -> tuple[list[int], list[str], list[str], list[str]]:
    indexed = list(enumerate(rows))
    forward = [row for _, row in sorted(indexed, key=lambda item: (_dst_stamp_key(item[1][3]), -item[0]))]
    reverse = [row for _, row in sorted(indexed, key=lambda item: (_dst_stamp_key(item[1][3]), item[0]))]
    flagged = [cutoff for cutoff in range(1, len(rows)) if forward[cutoff - 1][3] == forward[cutoff][3]]
    labels: list[str] = []
    for label in sorted({row[1] for row in rows if row[1] is not None}):
        mine = [row for row in forward if row[1] == label]
        if len(mine) > 1 and mine[0][3] == mine[1][3]:
            labels.append(label)
    return flagged, labels, [row[0] for row in forward], [row[0] for row in reverse]


def _dst_happy(root: Path, seed: int) -> Path:
    rng = random.Random(seed)
    rows = _dst_rows(rng, rng.randint(6, 24), (1000.0, 1000.5, 1001, None))
    db = _dst_source(root / f"tied-{seed}.db", rows)
    before = db.read_bytes()
    report = check_store(db, work_root=root)
    flagged, labels, forward, reverse = _dst_oracle(rows)
    assert canon(report) == canon(check_store(db, work_root=root))
    assert report["run_count"] == len(rows) == report["cutoffs_checked"]
    assert [row["cutoff"] for row in report["flagged_cutoffs"]] == flagged
    assert report["flagged_cutoff_count"] == len(flagged) and not report["truncated"]
    assert [row["label"] for row in report["flagged_labels"]] == labels
    assert report["ok"] == (not flagged and not labels)
    for row in report["flagged_cutoffs"]:
        cut = row["cutoff"]
        expected_forward = sorted(set(forward[:cut]) - set(reverse[:cut]))
        assert [item["run_key"] for item in row["forward_only"]] == expected_forward
        assert len(row["forward_only"]) == len(row["reverse_only"]) > 0
    listing, _ = _listing(db, len(rows))
    assert [run["run_key"] for run in listing] == forward
    assert db.read_bytes() == before
    return db


def _dst_options(root: Path, db: Path) -> None:
    full = check_store(db, work_root=root)
    count = full["run_count"]
    chosen = sorted({1, count, count + 5, *(row["cutoff"] for row in full["flagged_cutoffs"][:2])})
    picked = check_store(db, chosen, work_root=root)
    assert picked["cutoffs_past_end"] == 1 and picked["cutoffs_checked"] == len(chosen) - 1
    assert [row["cutoff"] for row in picked["flagged_cutoffs"]] == [
        row["cutoff"] for row in full["flagged_cutoffs"] if row["cutoff"] in chosen
    ]
    muted = check_store(db, max_findings=0, work_root=root)
    assert muted["flagged_cutoffs"] == [] == muted["flagged_labels"]
    assert muted["flagged_cutoff_count"] == full["flagged_cutoff_count"]
    assert muted["truncated"] == (not full["ok"])
    distinct = _dst_source(root / "distinct.db", [
        (f"run-{index}", ("alpha", "beta")[index % 2], f"id-{index}", 2000.0 + index) for index in range(9)
    ])
    control = check_store(distinct, work_root=root)
    assert control["ok"] and control["tie_groups"] == 0 and control["largest_tie"] == 1
    empty = _dst_source(root / "empty.db", [])
    blank = check_store(empty, work_root=root)
    assert blank["ok"] and blank["run_count"] == 0 == blank["cutoffs_checked"]
    for cutoffs, limit, findings in (([], MAX_LIMIT, 1), ([0], MAX_LIMIT, 1), (None, 0, 1), (None, MAX_LIMIT, -1)):
        _dst_refused(lambda cutoffs=cutoffs, limit=limit, findings=findings: check_store(
            db, cutoffs, limit, findings, work_root=root), "option")


def _dst_refused(action: Callable[[], Any], message: str) -> None:
    try:
        action()
    except (ValueError, sqlite3.Error):
        return
    raise AssertionError(f"expected a refusal: {message}")


def _dst_abort_hook(target: str, after: int) -> Hook:
    def hook(conn: sqlite3.Connection, name: str) -> None:
        if name == target:
            conn.execute(
                "CREATE TEMP TRIGGER injected_abort BEFORE INSERT ON runs "
                f"WHEN (SELECT COUNT(*) FROM runs) >= {after} BEGIN SELECT RAISE(ABORT, 'injected fault'); END"
            )

    return hook


def _dst_drop_hook(target: str, key: str) -> Hook:
    def hook(conn: sqlite3.Connection, name: str) -> None:
        if name == target:
            conn.execute(
                "CREATE TEMP TRIGGER injected_drop BEFORE INSERT ON runs "
                f"WHEN NEW.run_key = '{key}' BEGIN SELECT RAISE(IGNORE); END"
            )

    return hook


def _dst_faults(root: Path, db: Path, rng: random.Random) -> None:
    count = check_store(db, work_root=root)["run_count"]
    for target in ORDERS:
        after = rng.randrange(count)
        _dst_refused(lambda target=target, after=after: check_store(
            db, work_root=root, hook=_dst_abort_hook(target, after)), f"abort {target} {after}")
        key = f"run-{rng.randrange(count):03d}"
        _dst_refused(lambda target=target, key=key: check_store(
            db, work_root=root, hook=_dst_drop_hook(target, key)), f"drop {target} {key}")
        code, text, error = _dst_capture(["--db", str(db)], _dst_abort_hook(target, after))
        assert code == 2 and not text and "injected fault" in error and "Traceback" not in error
    garbage = root / "garbage.db"
    garbage.write_bytes(b"not a sqlite store" * 8)
    bare = root / "bare.db"
    with closing(sqlite3.connect(bare)) as conn:
        conn.execute("CREATE TABLE unrelated(x)")
    future = _dst_source(root / "future.db", [("run-x", "alpha", "id", 1.0)])
    with closing(sqlite3.connect(future)) as conn, conn:
        conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    texty = _dst_source(root / "texty.db", [("run-y", "alpha", "id", "yesterday")])
    for source in (root / "missing.db", garbage, bare, future, texty):
        _dst_refused(lambda source=source: check_store(source, work_root=root), str(source))
    _dst_refused(lambda: check_store(db, limit=count - 1, work_root=root), "limit")
    assert not list(root.glob("rs-store-tied-*"))


def _dst_cli(root: Path, db: Path) -> None:
    code, text, error = _dst_capture(["--help"])
    assert code == 0 and "--cutoff" in text and "--strict" in text and not error
    report = check_store(db, work_root=root)
    code, text, error = _dst_capture(["--db", str(db), "--json", "--strict"])
    assert code == int(not report["ok"]) and not error and text == canon(json.loads(text)) + "\n"
    assert json.loads(text)["flagged_cutoff_count"] == report["flagged_cutoff_count"]
    code, text, error = _dst_capture(["--db", str(db), "--json"])
    assert code == 0 and not error
    code, text, error = _dst_capture(["--db", str(db), "--max-findings", "1"])
    assert code == 0 and text.startswith("Store tied timestamps:") and f"runs={report['run_count']}" in text
    target = root / "nested" / "tied.json"
    code, text, error = _dst_capture(["--db", str(db), "--json", "--cutoff", "1", "--cutoff", "2", "--out", str(target)])
    written = target.read_text(encoding="utf-8")
    assert code == 0 and not text and not error and written == canon(json.loads(written)) + "\n"
    assert json.loads(written)["cutoffs_checked"] + json.loads(written)["cutoffs_past_end"] == 2
    before = db.read_bytes()
    for argv in (
        ["--db", str(db), "--out", str(db)], ["--db", str(db), "--out", str(db) + "-wal"],
        ["--db", str(db), "--cutoff", "0"], ["--db", str(db), "--limit", "-1"],
        ["--db", str(db), "--max-findings", "x"], ["--db", str(root / "absent.db")], [],
    ):
        code, text, error = _dst_capture(argv)
        assert code == 2 and not text and "error:" in error and "Traceback" not in error, argv
    assert db.read_bytes() == before and not Path(str(db) + "-wal").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    flagged_any = False
    for seed in DST_SEEDS:
        with tempfile.TemporaryDirectory(prefix=f"store-tied-{seed}-", dir=root) as raw:
            scenario = Path(raw)
            db = _dst_happy(scenario, seed)
            flagged_any = flagged_any or not check_store(db, work_root=scenario)["ok"]
            _dst_options(scenario, db)
            _dst_faults(scenario, db, random.Random(seed))
            _dst_cli(scenario, db)
    assert flagged_any


if __name__ == "__main__":
    raise SystemExit(main())
