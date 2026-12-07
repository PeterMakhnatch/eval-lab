from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_LABELS = 10_000
MAX_RUNS = 10_000
MAX_JUDGES = 64
MAX_MATCHES = 64
MAX_NAME = 256
MAX_AUDIT_BYTES = 4 << 20


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.audit_label_preflight",
        description="List unmatched audit labels and labels that match multiple run keys "
        "before a verdict is assigned.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--audits", required=True, type=Path, help="audit JSON keyed by run label")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict", action="store_true",
        help="exit 1 when a label is unmatched or matches multiple run keys",
    )
    parser.add_argument("--out", type=Path, help="write the report instead of printing it")
    return parser


def _limit(value: int, cap: int, name: str) -> None:
    if type(value) is not int or not 0 < value <= cap:
        raise ValueError(f"{name} must be an integer between 1 and {cap}")


def _name(value: object, kind: str) -> str:
    if type(value) is not str or not value or len(value) > MAX_NAME:
        raise ValueError(f"invalid {kind}")
    if any(char in value for char in "\r\n\x00"):
        raise ValueError(f"invalid {kind}")
    return value


def _object(pairs: list[tuple[Any, Any]]) -> dict[str, Any]:
    if len(pairs) > MAX_LABELS:
        raise ValueError(f"object exceeds {MAX_LABELS} keys")
    result: dict[str, Any] = {}
    for key, value in pairs:
        if type(key) is not str or key in result:
            raise ValueError(f"duplicate or invalid key: {key!r}")
        result[key] = value
    return result


def _read_bytes(path: Path) -> bytes:
    assert isinstance(path, Path)
    if not path.is_file():
        raise ValueError(f"audit file is missing: {path}")
    if path.stat().st_size > MAX_AUDIT_BYTES:
        raise ValueError(f"audit file exceeds {MAX_AUDIT_BYTES} bytes")
    raw = path.read_bytes()
    if len(raw) > MAX_AUDIT_BYTES:
        raise ValueError(f"audit file exceeds {MAX_AUDIT_BYTES} bytes")
    return raw


def _by_run(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw, object_pairs_hook=_object)
    except RecursionError as exc:
        raise ValueError("audit JSON is too deep") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("invalid audit JSON") from exc
    by_run = data.get("by_run") if isinstance(data, dict) else None
    if not isinstance(by_run, dict):
        raise ValueError("audit JSON must contain a by_run mapping of labels to judges")
    return by_run


def _require_verdict(label: str, judge: str, item: Mapping[str, Any]) -> None:
    verdict = item.get("verdict")
    check = item.get("citation_check")
    citations = item.get("citations")
    if type(verdict) is not str or not verdict or len(verdict) > MAX_NAME:
        raise ValueError(f"invalid verdict for {label} judge {judge}")
    if not isinstance(check, dict):
        raise ValueError(f"invalid citation_check for {label} judge {judge}")
    verified = check.get("verified_citations")
    rejected = check.get("rejected_citations")
    if "accepted" not in check or not isinstance(verified, list) or not isinstance(rejected, list):
        raise ValueError(f"invalid citation_check for {label} judge {judge}")
    if not isinstance(citations, list):
        raise ValueError(f"invalid citations for {label} judge {judge}")


def _judges(label: str, raw: object, max_judges: int) -> list[str]:
    if not isinstance(raw, dict):
        raise ValueError(f"expected a judge mapping for {label}")
    if len(raw) > max_judges:
        raise ValueError(f"judge limit exceeded for {label}: {max_judges}")
    names: list[str] = []
    for judge, item in raw.items():
        name = _name(judge, "judge")
        if not isinstance(item, dict):
            raise ValueError(f"expected a verdict object for {label} judge {name}")
        _require_verdict(label, name, item)
        names.append(name)
    names.sort()
    assert len(names) == len(set(names)) == len(raw) <= max_judges
    return names


def _load_audits(path: Path, max_labels: int, max_judges: int) -> dict[str, list[str]]:
    by_run = _by_run(_read_bytes(path))
    if len(by_run) > max_labels:
        raise ValueError(f"label limit exceeded: {max_labels}")
    loaded: dict[str, list[str]] = {}
    for label, judges in by_run.items():
        name = _name(label, "label")
        loaded[name] = _judges(name, judges, max_judges)
    assert len(loaded) == len(by_run) <= max_labels
    return loaded


def _pair(row: object) -> tuple[object, object]:
    if not isinstance(row, tuple) or len(row) != 2:
        raise ValueError("unexpected run row")
    return row[0], row[1]


def _load_runs(db_path: Path, max_runs: int) -> tuple[dict[str, list[str]], int]:
    assert isinstance(db_path, Path)
    if not db_path.is_file():
        raise ValueError(f"store database is missing: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        flag = conn.execute("PRAGMA query_only").fetchone()
        assert flag == (1,)
        fetched = conn.execute(
            "SELECT label, run_key FROM runs ORDER BY label, run_key LIMIT ?",
            (max_runs + 1,),
        ).fetchall()
    if len(fetched) > max_runs:
        raise ValueError(f"run limit exceeded: {max_runs}")
    grouped: dict[str, list[str]] = {}
    for row in fetched:
        label, run_key = _pair(row)
        name = _name(label, "run label")
        key = _name(run_key, "run_key")
        keys = grouped.setdefault(name, [])
        if len(keys) >= MAX_MATCHES:
            raise ValueError(f"label {name} matches more than {MAX_MATCHES} run keys")
        keys.append(key)
    for keys in grouped.values():
        keys.sort()
        assert keys == sorted(set(keys))
    return grouped, len(fetched)


def _base(label: str, judges: Sequence[str]) -> dict[str, Any]:
    return {"label": label, "judges": list(judges)}


def _classify(
    audits: Mapping[str, list[str]], runs: Mapping[str, list[str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    unmatched: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    ready: list[dict[str, Any]] = []
    for label in sorted(audits):
        judges = audits[label]
        keys = runs.get(label, [])
        base = _base(label, judges)
        if not keys:
            unmatched.append(base)
        elif len(keys) == 1:
            ready.append({**base, "run_key": keys[0]})
        else:
            ambiguous.append({**base, "run_keys": list(keys)})
    assert len(unmatched) + len(ambiguous) + len(ready) == len(audits) <= MAX_LABELS
    return unmatched, ambiguous, ready


def build_report(
    db_path: Path,
    audits_path: Path,
    *,
    max_labels: int = MAX_LABELS,
    max_runs: int = MAX_RUNS,
    max_judges: int = MAX_JUDGES,
) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(audits_path, Path)
    _limit(max_labels, MAX_LABELS, "max_labels")
    _limit(max_runs, MAX_RUNS, "max_runs")
    _limit(max_judges, MAX_JUDGES, "max_judges")
    audits = _load_audits(audits_path, max_labels, max_judges)
    runs, run_count = _load_runs(db_path, max_runs)
    unmatched, ambiguous, ready = _classify(audits, runs)
    report = {
        "schema": SCHEMA,
        "db": str(db_path),
        "audits": str(audits_path),
        "ok": not unmatched and not ambiguous,
        "label_count": len(audits),
        "run_count": run_count,
        "unmatched": unmatched,
        "ambiguous": ambiguous,
        "ready": ready,
        "read_only": True,
        "verdicts_assigned": 0,
    }
    assert report["read_only"] is True and report["verdicts_assigned"] == 0
    assert type(report["ok"]) is bool
    assert report["label_count"] == len(unmatched) + len(ambiguous) + len(ready)
    return report


def format_text(report: Mapping[str, Any]) -> str:
    assert report["schema"] == SCHEMA
    assert report["verdicts_assigned"] == 0 and report["read_only"] is True
    assert type(report["ok"]) is bool
    unmatched, ambiguous, ready = report["unmatched"], report["ambiguous"], report["ready"]
    assert len(unmatched) + len(ambiguous) + len(ready) == report["label_count"] <= MAX_LABELS
    lines = [
        f"schema={report['schema']} ok={report['ok']} labels={report['label_count']} "
        f"runs={report['run_count']} unmatched={len(unmatched)} "
        f"ambiguous={len(ambiguous)} ready={len(ready)} assigned=0"
    ]
    lines.extend(
        f"unmatched label={row['label']} judges={','.join(row['judges']) or 'none'}"
        for row in unmatched
    )
    lines.extend(
        f"ambiguous label={row['label']} run_keys={','.join(row['run_keys'])} "
        f"judges={','.join(row['judges']) or 'none'}"
        for row in ambiguous
    )
    lines.extend(
        f"ready label={row['label']} run_key={row['run_key']} judges={','.join(row['judges']) or 'none'}"
        for row in ready
    )
    return "\n".join(lines)


def _collides(left: Path, right: Path) -> bool:
    if left.resolve() == right.resolve():
        return True
    return left.exists() and right.exists() and left.samefile(right)


def _paths(args: argparse.Namespace) -> tuple[Path, Path, Path | None]:
    db, audits, out = args.db, args.audits, args.out
    if not isinstance(db, Path) or not isinstance(audits, Path):
        raise ValueError("database and audit paths are required")
    if out is not None and not isinstance(out, Path):
        raise ValueError("output path is invalid")
    return db, audits, out


def _publish(out: Path | None, as_json: bool, report: Mapping[str, Any]) -> None:
    rendered = canon(report) if as_json else format_text(report)
    if out is None:
        print(rendered)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        db, audits, out = _paths(args)
        if out is not None and (_collides(out, db) or _collides(out, audits)):
            raise ValueError("output must not overwrite the store or the audit file")
        report = build_report(db, audits)
        _publish(out, bool(args.json), report)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    assert type(report["ok"]) is bool
    return int(bool(args.strict) and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _judge_item() -> dict[str, Any]:
    return {
        "verdict": "accept-me",
        "citations": [],
        "citation_check": {
            "accepted": True,
            "verified_citations": [],
            "rejected_citations": [],
        },
    }


def _write_audits(path: Path, labels: Mapping[str, tuple[str, ...]]) -> None:
    assert len(labels) <= MAX_LABELS
    by_run = {
        label: {judge: _judge_item() for judge in judges}
        for label, judges in labels.items()
    }
    assert len(by_run) == len(labels)
    path.write_text(canon({"by_run": by_run}), encoding="utf-8")


def _seed(db: Path, rows: Sequence[tuple[str, str]], kept: tuple[str, str] | None = None) -> None:
    assert 0 < len(rows) <= MAX_RUNS
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany(
            "INSERT INTO runs(run_key,label,task,mode,reward) VALUES (?,?,?,?,?)",
            [(key, label, "api", "team", 1.0) for key, label in rows],
        )
        if kept is not None:
            conn.execute(
                "INSERT INTO audits(run_key,judge,verdict,accepted,verified_count,rejected_count) "
                "VALUES (?,?,?,?,?,?)",
                (kept[0], kept[1], "already-set", 1, 0, 0),
            )


def _insert_run(db: Path, key: str, label: str | None) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.execute(
            "INSERT INTO runs(run_key,label,task,mode,reward) VALUES (?,?,?,?,?)",
            (key, label, "api", "team", 1.0),
        )


def _audit_rows(db: Path) -> list[tuple[object, ...]]:
    with closing(store._readonly(db)) as conn:
        conn.execute("PRAGMA query_only=ON")
        return list(conn.execute(
            "SELECT run_key,judge,verdict FROM audits ORDER BY run_key,judge"
        ).fetchall())


def _raises(action: Callable[[], object], exc_type: type[BaseException], needle: str) -> None:
    try:
        action()
    except exc_type as exc:
        assert needle in str(exc), exc
        return
    raise AssertionError(needle)


def _dst_lists(db: Path, audits: Path) -> None:
    _seed(
        db,
        (("shared-b", "shared"), ("solo", "solo"), ("shared-a", "shared"), ("other", "other")),
        ("solo", "kept"),
    )
    _write_audits(audits, {
        "solo": ("alpha",),
        "shared": ("beta", "alpha"),
        "ghost": ("alpha",),
        "Solo": ("alpha",),
    })
    before, rows = db.read_bytes(), _audit_rows(db)
    report = build_report(db, audits)
    assert report == build_report(db, audits)
    assert report["ok"] is False and report["verdicts_assigned"] == 0 and report["read_only"] is True
    assert report["label_count"] == 4 and report["run_count"] == 4
    assert report["unmatched"] == [
        {"label": "Solo", "judges": ["alpha"]},
        {"label": "ghost", "judges": ["alpha"]},
    ]
    assert report["ambiguous"] == [{
        "label": "shared", "judges": ["alpha", "beta"], "run_keys": ["shared-a", "shared-b"],
    }]
    assert report["ready"] == [{"label": "solo", "judges": ["alpha"], "run_key": "solo"}]
    listed = (*report["unmatched"], *report["ambiguous"], *report["ready"])
    assert all(row["label"] != "other" for row in listed)
    assert db.read_bytes() == before
    assert _audit_rows(db) == rows == [("solo", "kept", "already-set")]
    text = format_text(report)
    assert "unmatched label=ghost" in text and "ambiguous label=shared run_keys=shared-a,shared-b" in text
    assert "assigned=0" in text and "accept-me" not in text and "already-set" not in text


def _dst_clean(db: Path, audits: Path) -> None:
    _seed(db, (("solo", "solo"),))
    _write_audits(audits, {"solo": ("alpha",)})
    before = db.read_bytes()
    report = build_report(db, audits)
    assert report["ok"] is True and report["verdicts_assigned"] == 0 and report["read_only"] is True
    assert report["unmatched"] == [] and report["ambiguous"] == []
    assert report["ready"] == [{"label": "solo", "judges": ["alpha"], "run_key": "solo"}]
    assert report["label_count"] == 1 and report["run_count"] == 1
    assert "accept-me" not in canon(report)
    assert db.read_bytes() == before and _audit_rows(db) == []


def _dst_bad_files(root: Path, db: Path, audits: Path) -> None:
    _raises(lambda: build_report(db, root / "missing.json"), ValueError, "missing")
    _raises(lambda: build_report(root / "missing.db", audits), ValueError, "missing")
    _raises(lambda: build_report(db, root), ValueError, "missing")
    bad = root / "bad.json"
    bad.write_text("{", encoding="utf-8")
    _raises(lambda: build_report(db, bad), ValueError, "invalid audit JSON")
    bad.write_text("{}", encoding="utf-8")
    _raises(lambda: build_report(db, bad), ValueError, "by_run")
    bad.write_text('{"by_run": []}', encoding="utf-8")
    _raises(lambda: build_report(db, bad), ValueError, "by_run")
    bad.write_text('{"by_run": {"solo": []}}', encoding="utf-8")
    _raises(lambda: build_report(db, bad), ValueError, "judge mapping")
    bad.write_text('{"by_run": {"solo": {"alpha": {}}}}', encoding="utf-8")
    _raises(lambda: build_report(db, bad), ValueError, "verdict")
    bad.write_text('{"by_run": {"bad\\nlabel": {}}}', encoding="utf-8")
    _raises(lambda: build_report(db, bad), ValueError, "invalid label")
    bad.write_bytes(b'{"by_run": {"solo": {}, "solo": {}}}')
    _raises(lambda: build_report(db, bad), ValueError, "duplicate")
    bad.write_bytes(b"\xff")
    _raises(lambda: build_report(db, bad), ValueError, "invalid audit JSON")
    huge = root / "huge.json"
    with huge.open("wb") as stream:
        stream.truncate(MAX_AUDIT_BYTES + 1)
    _raises(lambda: build_report(db, huge), ValueError, "exceeds")


def _dst_limits(root: Path) -> None:
    db, audits = root / "limits.db", root / "limits.json"
    _seed(db, (("solo", "solo"), ("other", "other")))
    _write_audits(audits, {"solo": ("alpha",), "other": ("alpha",)})
    _raises(lambda: build_report(db, audits, max_labels=1), ValueError, "label limit exceeded")
    _write_audits(audits, {"solo": ("alpha", "beta")})
    _raises(lambda: build_report(db, audits, max_judges=1), ValueError, "judge limit exceeded")
    _raises(lambda: build_report(db, audits, max_runs=1), ValueError, "run limit exceeded")
    _raises(lambda: build_report(db, audits, max_labels=True), ValueError, "max_labels")
    crowd, crowd_audits = root / "crowd.db", root / "crowd.json"
    _seed(crowd, [(f"k{index:02d}", "crowd") for index in range(MAX_MATCHES + 1)])
    _write_audits(crowd_audits, {"crowd": ("alpha",)})
    _raises(lambda: build_report(crowd, crowd_audits), ValueError, "more than")
    bare = root / "bare.db"
    sqlite3.connect(bare).close()
    _raises(lambda: build_report(bare, audits), sqlite3.Error, "runs")
    _write_audits(audits, {})
    _insert_run(root / "null.db", "nil", None)
    _raises(lambda: build_report(root / "null.db", audits), ValueError, "invalid run label")
    _insert_run(root / "blank.db", "", "solo")
    _raises(lambda: build_report(root / "blank.db", audits), ValueError, "invalid run_key")


def _dst_help() -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    assert "--json" in output and "--strict" in output and "--out" in output
    assert "--db" in output and "--audits" in output


def _dst_cli(root: Path, mixed: Path, audits: Path, clean: Path, clean_audits: Path) -> None:
    _dst_help()
    args = ("--db", str(mixed), "--audits", str(audits))
    code, output, errors = _capture((*args, "--json"))
    assert code == 0 and errors == "" and output == canon(build_report(mixed, audits)) + "\n"
    assert "accept-me" not in output and "already-set" not in output
    code, text, errors = _capture((*args, "--strict"))
    assert code == 1 and errors == "" and "unmatched label=ghost" in text
    assert "ambiguous label=shared" in text and "assigned=0" in text
    target = root / "nested" / "report.json"
    assert _capture((*args, "--json", "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    clean_args = ("--db", str(clean), "--audits", str(clean_audits), "--strict", "--json")
    code, clean_out, errors = _capture(clean_args)
    assert code == 0 and errors == "" and json.loads(clean_out)["ok"] is True
    before, audits_before = mixed.read_bytes(), audits.read_bytes()
    invalid = (
        (),
        ("--db", str(mixed)),
        (*args, "--out", str(mixed)),
        (*args, "--out", str(audits)),
        (*args, "--nope"),
        ("--db", str(root / "missing.db"), "--audits", str(audits)),
    )
    for argv in invalid:
        code, rejected, errors = _capture(argv)
        assert code == 2 and rejected == "" and "error:" in errors
    assert mixed.read_bytes() == before and audits.read_bytes() == audits_before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    mixed, audits = root / "mixed.db", root / "audits.json"
    clean, clean_audits = root / "clean.db", root / "clean-audits.json"
    _dst_lists(mixed, audits)
    _dst_clean(clean, clean_audits)
    _dst_bad_files(root, mixed, audits)
    _dst_limits(root)
    _dst_cli(root, mixed, audits, clean, clean_audits)


if __name__ == "__main__":
    raise SystemExit(main())
