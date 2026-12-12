from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

MAX_FILE_BYTES, MAX_FILES, MAX_STEPS, MAX_REFS = 16 << 20, 4_096, 200_000, 400_000
MAX_DIR_ENTRIES, MAX_WALK, MIN_MATCH, MAX_MATCH, MAX_FRAME = 8_192, 8_192, 64, 1 << 20, 64 * 1024
MAX_TRIE_NODES, MAX_TRIE_BYTES, MAX_TRIE_BLOBS, MAX_SEEDS, MAX_SEED_LINES = 500_000, 32 << 20, 50_000, 20_000, 4_096
MAX_FTS_CHARS, MAX_SHOW_CHARS, MAX_SEARCH, SCHEMA_VERSION = 8_000, 16_384, 200, 1
STATS_KEYS = ("raw_bytes", "dedup_bytes", "compression_ratio", "unique_blocks", "total_refs")
_SCHEMA = ("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)", "CREATE TABLE IF NOT EXISTS blobs(digest TEXT PRIMARY KEY, body BLOB NOT NULL, nbytes INTEGER NOT NULL, fts_rowid INTEGER NOT NULL)", "CREATE TABLE IF NOT EXISTS runs(run_id TEXT NOT NULL, seat TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL, raw_bytes INTEGER NOT NULL, PRIMARY KEY(run_id, seat))", "CREATE TABLE IF NOT EXISTS step_refs(run_id TEXT NOT NULL, seat TEXT NOT NULL, step_idx INTEGER NOT NULL, ref_idx INTEGER NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(run_id, seat, step_idx, ref_idx))", "CREATE INDEX IF NOT EXISTS step_refs_digest ON step_refs(digest)", "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(digest UNINDEXED, text)")


class _Trie:
    def __init__(self) -> None:
        self.nodes: list[dict[int, int]] = [{}]
        self.mark: list[str | None] = [None]
        self.marks = self.stored = 0

    def add(self, body: bytes, digest: str) -> None:
        assert body and len(digest) == 64
        if self.stored >= MAX_TRIE_BYTES or len(self.nodes) + len(body) >= MAX_TRIE_NODES:
            return
        node = 0
        for byte in body:
            nxt = self.nodes[node].get(byte)
            if nxt is None:
                nxt = len(self.nodes)
                self.nodes.append({})
                self.mark.append(None)
                self.nodes[node][byte] = nxt
            node = nxt
        if self.mark[node] is None:
            self.marks += 1
        self.mark[node] = digest
        self.stored += len(body)

    def longest(self, data: bytes, offset: int) -> tuple[int, str | None]:
        node, best, found, index = 0, 0, None, offset
        end = min(len(data), offset + MAX_MATCH)
        while index < end:
            nxt = self.nodes[node].get(data[index])
            if nxt is None:
                break
            node = nxt
            marked = self.mark[node]
            if marked is not None and index - offset + 1 >= MIN_MATCH:
                best, found = index - offset + 1, marked
            index += 1
        return best, found


def _connect(db_path: Path) -> sqlite3.Connection:
    assert isinstance(db_path, Path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    for statement in _SCHEMA:
        conn.execute(statement)
    conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == (str(SCHEMA_VERSION),)
    return conn


def _readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise ValueError(f"database not found: {db_path}")
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


def _insert_blob(conn: sqlite3.Connection, trie: _Trie, body: bytes) -> str:
    assert body
    digest = hashlib.sha256(body).hexdigest()
    assert len(digest) == 64
    found = conn.execute("SELECT body FROM blobs WHERE digest=?", (digest,)).fetchone()
    if found is not None:
        assert bytes(found[0]) == body
        return digest
    text = body.decode("utf-8", errors="replace").replace("\x00", "")[:MAX_FTS_CHARS]
    rowid = conn.execute("INSERT INTO chunks_fts(digest, text) VALUES (?, ?)", (digest, text)).lastrowid
    assert rowid is not None
    conn.execute("INSERT INTO blobs(digest, body, nbytes, fts_rowid) VALUES (?, ?, ?, ?)", (digest, body, len(body), rowid))
    if len(body) >= MIN_MATCH:
        trie.add(body, digest)
    return digest


def _blob(conn: sqlite3.Connection, digest: str) -> bytes:
    found = conn.execute("SELECT body FROM blobs WHERE digest=?", (digest,)).fetchone()
    assert found is not None and hashlib.sha256(bytes(found[0])).hexdigest() == digest
    return bytes(found[0])


def _seed(data: bytes, lines: list[bytes], conn: sqlite3.Connection, trie: _Trie) -> None:
    index = found = 0
    while index < len(data) and found < MAX_SEEDS:
        if data[index] != 34:
            index += 1
            continue
        end = index + 1
        while end < len(data):
            if data[end] == 92 and end + 1 < len(data):
                end += 2
                continue
            if data[end] == 34:
                break
            end += 1
        if end < len(data) and end - index + 1 >= MIN_MATCH:
            _insert_blob(conn, trie, data[index:end + 1])
            found += 1
        index = end + 1 if end < len(data) else len(data)
    bares = [line[:-2] if line.endswith(b"\r\n") else line[:-1] if line.endswith(b"\n") else line for line in lines[:MAX_SEED_LINES]]
    start = guard = 0
    while start < len(bares):
        guard += 1
        assert guard <= len(bares) + 1
        if start + 1 >= len(bares):
            break
        limit = min(len(bares[start]), len(bares[start + 1]), MAX_MATCH)
        shared_end = 0
        while shared_end < limit and bares[start][shared_end] == bares[start + 1][shared_end]:
            shared_end += 1
        shared = bares[start][:shared_end]
        end = start + 2
        while end < len(bares) and len(shared) >= MIN_MATCH and bares[end].startswith(shared) and end - start < MAX_SEED_LINES:
            end += 1
        if len(shared) >= MIN_MATCH and end - start >= 2:
            _insert_blob(conn, trie, shared)
            previous = bares[start]
            for bare in bares[start + 1:end]:
                delta = bare[len(previous):] if bare.startswith(previous) else b""
                if len(delta) >= MIN_MATCH:
                    _insert_blob(conn, trie, delta)
                previous = bare
            start = end
        else:
            start += 1


def _substitute(data: bytes, conn: sqlite3.Connection, trie: _Trie) -> list[str]:
    refs: list[str] = []
    index = guard = 0
    while index < len(data):
        guard += 1
        assert guard <= len(data) + 1 and len(refs) < MAX_REFS
        length, digest = trie.longest(data, index) if trie.marks else (0, None)
        if digest is not None and length >= MIN_MATCH:
            refs.append(digest)
            index += length
            continue
        end, limit = index + 1, min(len(data), index + MAX_FRAME)
        while end < limit:
            length, digest = trie.longest(data, end) if trie.marks else (0, None)
            if digest is not None and length >= MIN_MATCH:
                break
            end += 1
        refs.append(_insert_blob(conn, trie, data[index:end]))
        index = end
    return refs


def _encode(data: bytes, conn: sqlite3.Connection, trie: _Trie) -> list[list[str]]:
    assert len(data) <= MAX_FILE_BYTES
    parts = data.splitlines(keepends=True) if data else []
    assert b"".join(parts) == data
    lines = [data] if len(parts) > MAX_STEPS else parts
    _seed(data, lines, conn, trie)
    steps = [_substitute(line, conn, trie) for line in lines]
    assert len(steps) <= MAX_STEPS
    return steps


def _concat(conn: sqlite3.Connection, steps: list[list[str]]) -> bytes:
    parts: list[bytes] = []
    total = 0
    for refs in steps:
        for digest in refs:
            total += 1
            assert total <= MAX_REFS
            parts.append(_blob(conn, digest))
    return b"".join(parts)


def _identity(path: Path, root: Path, head: bytes) -> tuple[str, str, str]:
    sample = head[:2400]
    if path.name == "trajectory.json":
        seat = "agent" if path.parent.name == "agent" else "main"
        base, kind = (path.parent.parent if path.parent.name == "agent" else path.parent), "harbor"
    elif path.name == "events.jsonl":
        seat, base, kind = "events", path.parent, "events"
    else:
        assert path.name.endswith(".stdout.log")
        seat, base = path.name[: -len(".stdout.log")], path.parent
        if b"mini-swarm" in sample[:240]:
            kind = "mini-swarm"
        elif b"item.completed" in sample or b"thread.started" in sample[:400]:
            kind = "codex"
        elif b'"type":"assistant"' in sample or b'"type": "assistant"' in sample:
            kind = "claude"
        else:
            kind = "omp" if sample.lstrip().startswith(b"{") else "text"
    try:
        rel = base.resolve().relative_to(root.resolve())
    except ValueError:
        rel = Path(base.name)
    run_id = base.name if rel.as_posix() in ("", ".") else rel.as_posix()
    assert run_id and seat and kind
    return run_id, seat, kind


def _discover(root: Path) -> list[Path]:
    if not root.exists():
        raise ValueError(f"source not found: {root}")
    if root.is_file():
        if root.is_symlink() or not (root.name.endswith(".stdout.log") or root.name in ("events.jsonl", "trajectory.json")):
            raise ValueError(f"not a trajectory source: {root}")
        return [root]
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    found: list[Path] = []
    pending = [root]
    scanned = 0
    while pending and len(found) < MAX_FILES:
        scanned += 1
        assert scanned <= MAX_WALK
        current = pending.pop()
        children: list[Path] = []
        for child in current.iterdir():
            children.append(child)
            if len(children) > MAX_DIR_ENTRIES:
                break
        for child in sorted(children, key=lambda item: item.name):
            if child.is_symlink():
                continue
            if child.is_dir() and len(pending) < MAX_WALK:
                pending.append(child)
            elif child.is_file() and len(found) < MAX_FILES and (
                child.name.endswith(".stdout.log") or child.name in ("events.jsonl", "trajectory.json")
            ):
                found.append(child)
    if not found:
        raise ValueError(f"no trajectory sources under {root}")
    return found


def _read_limited(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular file: {path}")
    data = path.read_bytes()
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"file exceeds size limit: {path}")
    return data


def _write_run(conn: sqlite3.Connection, run_id: str, seat: str, kind: str, path: str, raw: int, steps: list[list[str]]) -> None:
    conn.execute("DELETE FROM step_refs WHERE run_id=? AND seat=?", (run_id, seat))
    conn.execute(
        "INSERT INTO runs(run_id, seat, kind, path, raw_bytes) VALUES (?,?,?,?,?) "
        "ON CONFLICT(run_id, seat) DO UPDATE SET kind=excluded.kind, path=excluded.path, raw_bytes=excluded.raw_bytes",
        (run_id, seat, kind, path, raw),
    )
    total = 0
    for step_idx, refs in enumerate(steps):
        assert step_idx < MAX_STEPS
        for ref_idx, digest in enumerate(refs):
            total += 1
            assert total <= MAX_REFS and len(digest) == 64
            conn.execute(
                "INSERT INTO step_refs(run_id, seat, step_idx, ref_idx, digest) VALUES (?,?,?,?,?)",
                (run_id, seat, step_idx, ref_idx, digest),
            )


def _gc(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT fts_rowid FROM blobs WHERE digest NOT IN (SELECT digest FROM step_refs)").fetchall()
    assert len(rows) <= MAX_TRIE_BLOBS + MAX_FILES
    for index, (rowid,) in enumerate(rows):
        assert index <= MAX_TRIE_BLOBS + MAX_FILES
        conn.execute("DELETE FROM chunks_fts WHERE rowid=?", (rowid,))
    conn.execute("DELETE FROM blobs WHERE digest NOT IN (SELECT digest FROM step_refs)")


def _stats_from(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = [conn.execute(sql).fetchone() for sql in (
        "SELECT COALESCE(SUM(raw_bytes),0) FROM runs",
        "SELECT COALESCE(SUM(nbytes),0) FROM blobs",
        "SELECT COUNT(*) FROM blobs",
        "SELECT COUNT(*) FROM step_refs",
    )]
    assert all(row is not None for row in rows)
    raw, dedup, unique, refs = (int(row[0]) for row in rows)
    assert raw >= dedup >= 0 and refs >= unique >= 0
    result = {
        "raw_bytes": raw,
        "dedup_bytes": dedup,
        "compression_ratio": round(raw / dedup, 6) if dedup else 1.0,
        "unique_blocks": unique,
        "total_refs": refs,
    }
    assert tuple(result) == STATS_KEYS
    return result


def ingest_path(db_path: Path, source: Path) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(source, Path)
    files = _discover(source)
    root = source if source.is_dir() else source.parent
    with closing(_connect(db_path)) as conn, conn:
        trie = _Trie()
        for digest, body in conn.execute(
            "SELECT digest, body FROM blobs WHERE nbytes>=? ORDER BY nbytes DESC LIMIT ?", (MIN_MATCH, MAX_TRIE_BLOBS)
        ):
            assert isinstance(digest, str)
            trie.add(bytes(body), digest)
            if trie.stored >= MAX_TRIE_BYTES:
                break
        for path in files:
            data = _read_limited(path)
            run_id, seat, kind = _identity(path, root, data[:2400])
            steps = _encode(data, conn, trie)
            assert _concat(conn, steps) == data
            _write_run(conn, run_id, seat, kind, str(path), len(data), steps)
        _gc(conn)
        stats = _stats_from(conn)
    stats["files"] = len(files)
    assert stats["files"] == len(files) <= MAX_FILES
    return stats


def store_stats(db_path: Path) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    with closing(_readonly(db_path)) as conn:
        return _stats_from(conn)


def reconstruct(db_path: Path, run_id: str, seat: str) -> bytes:
    assert isinstance(db_path, Path) and run_id and seat
    with closing(_readonly(db_path)) as conn:
        found = conn.execute("SELECT raw_bytes FROM runs WHERE run_id=? AND seat=?", (run_id, seat)).fetchone()
        if found is None:
            raise ValueError(f"missing transcript: {run_id}/{seat}")
        rows = conn.execute(
            "SELECT digest FROM step_refs WHERE run_id=? AND seat=? ORDER BY step_idx, ref_idx",
            (run_id, seat),
        ).fetchall()
        assert len(rows) <= MAX_REFS
        out = b"".join(_blob(conn, digest) for (digest,) in rows)
        assert len(out) == int(found[0]) <= MAX_FILE_BYTES
        return out


def _fts_query(query: str) -> str:
    assert isinstance(query, str) and len(query) <= 512
    tokens = [part for part in "".join(ch if ch.isalnum() else " " for ch in query).split() if part]
    if not tokens:
        raise ValueError("empty search")
    return " ".join(f'"{token}"' for token in tokens[:32])


def search_chunks(db_path: Path, query: str, limit: int = 25) -> list[dict[str, Any]]:
    assert isinstance(db_path, Path) and type(limit) is int and 0 < limit <= MAX_SEARCH
    with closing(_readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT digest FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT ?",
            (_fts_query(query), MAX_SEARCH),
        ).fetchall()
        hits: list[dict[str, Any]] = []
        for digest in sorted({str(row[0]) for row in rows}):
            refs = conn.execute(
                "SELECT run_id, seat, step_idx FROM step_refs WHERE digest=? ORDER BY run_id, seat, step_idx LIMIT ?",
                (digest, limit),
            ).fetchall()
            hits.extend(
                {"run_id": run_id, "seat": seat, "step_idx": int(step_idx), "digest": digest}
                for run_id, seat, step_idx in refs
            )
        hits.sort(key=lambda item: (item["run_id"], item["seat"], item["step_idx"], item["digest"]))
        assert len(hits) <= MAX_SEARCH * limit
        return hits[:limit]


def show_transcript(db_path: Path, run_id: str, seat: str) -> dict[str, Any]:
    data = reconstruct(db_path, run_id, seat)
    text = data.decode("utf-8", errors="replace")
    return {"run_id": run_id, "seat": seat, "byte_count": len(data), "sha256": hashlib.sha256(data).hexdigest(), "truncated": len(text) > MAX_SHOW_CHARS, "text": text[:MAX_SHOW_CHARS]}


def _format_report(command: str, report: Any) -> str:
    if command in ("ingest", "stats"):
        lines = [f"files: {report['files']}"] if "files" in report else []
        return "\n".join([*lines, *(f"{key}: {report[key]}" for key in STATS_KEYS)])
    if command == "search":
        rows = [f"hits: {len(report)}", *(f"{hit['run_id']} {hit['seat']} {hit['step_idx']} {hit['digest']}" for hit in report)]
        return "\n".join(rows)
    return "\n".join((
        f"run_id: {report['run_id']}", f"seat: {report['seat']}", f"byte_count: {report['byte_count']}",
        f"sha256: {report['sha256']}", f"truncated: {report['truncated']}", "transcript:", report["text"],
    ))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.cas_store")
    sub = parser.add_subparsers(dest="command", required=True)
    specs = (
        ("ingest", (("--source", Path),)),
        ("stats", ()),
        ("search", (("--query", str), ("--limit", int))),
        ("show", (("--run-id", str), ("--seat", str))),
    )
    for name, extras in specs:
        cmd = sub.add_parser(name)
        cmd.add_argument("--db", type=Path, required=True)
        cmd.add_argument("--json", action="store_true")
        for flag, kind in extras:
            if flag == "--limit":
                cmd.add_argument(flag, type=kind, default=25)
            else:
                cmd.add_argument(flag, type=kind, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "ingest":
            report: Any = ingest_path(args.db, args.source)
        elif args.command == "stats":
            report = store_stats(args.db)
        elif args.command == "search":
            if args.limit <= 0 or args.limit > MAX_SEARCH:
                parser.error("--limit must be a positive integer <= 200")
            report = search_chunks(args.db, args.query, args.limit)
        elif args.command == "show":
            report = show_transcript(args.db, args.run_id, args.seat)
        else:
            parser.error(f"unknown command: {args.command}")
        text = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if args.json else _format_report(args.command, report)
        sys.stdout.write(text + "\n")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc) or type(exc).__name__)
    return 0


def _dst_line(row: dict[str, Any]) -> bytes:
    return json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _dst_formats(root: Path) -> dict[tuple[str, str], bytes]:
    specs = (
        ("omp", "solo", "omp/solo.stdout.log", _dst_line({"message": {"content": "checking", "role": "assistant"}, "type": "message_end"})),
        ("claude", "solo", "claude/solo.stdout.log", _dst_line({"message": {"content": [{"text": "Running the tests.", "type": "text"}]}, "type": "assistant"})),
        ("codex", "solo", "codex/solo.stdout.log", _dst_line({"item": {"text": "Done.", "type": "agent_message"}, "type": "item.completed"})),
        ("swarm", "a", "swarm/a.stdout.log", "\u256d mini-swarm \u256e\n\nstep 1 of 3\n".encode()),
        ("ev", "events", "ev/events.jsonl", b"".join(_dst_line({"data": {"text": "hello"}, "kind": "note", "seat": "a", "seq": seq, "ts": float(seq)}) for seq in (1, 2, 3))),
        ("job/trial", "agent", "job/trial/agent/trajectory.json", _dst_line({"steps": [{"message": "fix harbor bug needleharbor", "source": "user", "step_id": 1}]})),
    )
    files: dict[tuple[str, str], bytes] = {}
    for run_id, seat, rel, data in specs:
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        files[(run_id, seat)] = data
    return files


def _dst_history() -> bytes:
    shared = b"SYSTEM needlecas " + b"P" * 4096
    return b"".join(shared + f" turn {index} tail".encode() + b"\n" for index in range(8))


def _dst_roundtrip(root: Path) -> None:
    expected = _dst_formats(root)
    db = root / "cas.db"
    report = ingest_path(db, root)
    assert report["files"] == len(expected)
    for (run_id, seat), data in expected.items():
        assert reconstruct(db, run_id, seat) == data
    with closing(_readonly(db)) as conn:
        kinds = {(row[0], row[1]): row[2] for row in conn.execute("SELECT run_id, seat, kind FROM runs")}
    assert kinds == {
        ("omp", "solo"): "omp", ("claude", "solo"): "claude", ("codex", "solo"): "codex",
        ("swarm", "a"): "mini-swarm", ("ev", "events"): "events", ("job/trial", "agent"): "harbor",
    }
    assert ingest_path(db, root) == report


def _dst_cli(root: Path) -> None:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help must exit")
    assert out.getvalue().strip() and err.getvalue() == "" and "ingest" in out.getvalue()
    payload = _dst_history()
    folder = root / "hist"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "solo.stdout.log").write_bytes(payload)
    db = root / "cas.db"
    with redirect_stdout(StringIO()) as output:
        assert main(["ingest", "--db", str(db), "--source", str(folder), "--json"]) == 0
    report = json.loads(output.getvalue())
    assert report["compression_ratio"] > 5 and report == ingest_path(db, folder) == store_stats(db) | {"files": 1}
    assert report["raw_bytes"] > report["dedup_bytes"] and report["total_refs"] >= report["unique_blocks"] > 0
    assert reconstruct(db, "hist", "solo") == payload
    assert ingest_path(root / "other.db", folder) == report
    with redirect_stdout(StringIO()) as output:
        assert main(["stats", "--db", str(db)]) == 0
    assert "raw_bytes:" in output.getvalue() and "unique_blocks:" in output.getvalue()
    with redirect_stdout(StringIO()) as output:
        assert main(["search", "--db", str(db), "--query", "needlecas", "--json"]) == 0
    hits = json.loads(output.getvalue())
    assert hits and hits[0]["seat"] == "solo" and search_chunks(db, "absenttokenzz") == []
    with redirect_stdout(StringIO()) as output:
        assert main(["show", "--db", str(db), "--run-id", "hist", "--seat", "solo"]) == 0
    assert "needlecas" in output.getvalue()
    shown = show_transcript(db, "hist", "solo")
    assert shown["byte_count"] == len(payload) and shown["sha256"] == hashlib.sha256(payload).hexdigest()
    for argv in (["search", "--db", str(db), "--query", "needlecas", "--limit", "0"], ["ingest", "--db", str(db), "--source", str(root / "missing")]):
        captured = StringIO()
        try:
            with redirect_stderr(captured), redirect_stdout(StringIO()):
                main(argv)
        except SystemExit as exc:
            assert exc.code == 2 and "Traceback" not in captured.getvalue()
        else:
            raise AssertionError(argv)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_roundtrip(root / "roundtrip")
    _dst_cli(root / "cli")


if __name__ == "__main__":
    raise SystemExit(main())
