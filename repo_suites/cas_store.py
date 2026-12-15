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
MAX_FTS_CHARS, MAX_SHOW_CHARS, MAX_SEARCH, SCHEMA_VERSION = 1 << 20, 16_384, 200, 2
STATS_KEYS = ("raw_bytes", "dedup_bytes", "payload_dedup_ratio", "physical_db_bytes", "unique_blocks", "total_refs", "indexed_blocks", "truncated_index_blocks")
_SCHEMA = ("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)", "CREATE TABLE IF NOT EXISTS blobs(digest TEXT PRIMARY KEY, body BLOB NOT NULL, nbytes INTEGER NOT NULL, fts_rowid INTEGER, fts_truncated INTEGER NOT NULL DEFAULT 0)", "CREATE TABLE IF NOT EXISTS transcripts(run_id TEXT NOT NULL, seat TEXT NOT NULL, transcript_format TEXT NOT NULL, orchestration_mode TEXT, path TEXT NOT NULL, raw_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(run_id, seat))", "CREATE TABLE IF NOT EXISTS run_map(run_key TEXT NOT NULL, run_id TEXT NOT NULL, seat TEXT NOT NULL, event_head TEXT, source_sha256 TEXT NOT NULL, PRIMARY KEY(run_key, run_id, seat))", "CREATE TABLE IF NOT EXISTS step_refs(run_id TEXT NOT NULL, seat TEXT NOT NULL, step_idx INTEGER NOT NULL, ref_idx INTEGER NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(run_id, seat, step_idx, ref_idx))", "CREATE INDEX IF NOT EXISTS step_refs_digest ON step_refs(digest)", "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, content='')")


class _Trie:
    def __init__(self, index_fts: bool) -> None:
        self.nodes: list[dict[int, int]] = [{}]
        self.mark: list[str | None] = [None]
        self.marks, self.stored, self.index_fts = 0, 0, index_fts

    def add(self, body: bytes, digest: str) -> None:
        assert body and len(digest) == 64
        if self.stored >= MAX_TRIE_BYTES or len(self.nodes) + len(body) >= MAX_TRIE_NODES:
            return
        node = 0
        for byte in body:
            if (nxt := self.nodes[node].get(byte)) is None:
                nxt = len(self.nodes)
                self.nodes.append({})
                self.mark.append(None)
                self.nodes[node][byte] = nxt
            node = nxt
        self.marks += self.mark[node] is None
        self.mark[node], self.stored = digest, self.stored + len(body)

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


def is_cas_db(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('step_refs','transcripts') LIMIT 1").fetchone() is not None


def _connect(db_path: Path) -> sqlite3.Connection:
    assert isinstance(db_path, Path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('runs','meta')")}
        if "runs" in tables:
            raise ValueError("warehouse-shaped database; keep CAS in a separate file")
        found = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if "meta" in tables else None
        if found is not None and found[0] != str(SCHEMA_VERSION):
            raise ValueError(f"unsupported CAS schema version {found[0]}; re-ingest into a new file")
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == (str(SCHEMA_VERSION),)
        return conn
    except Exception:
        conn.close()
        raise


def _readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise ValueError(f"database not found: {db_path}")
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


def _fts_text(body: bytes) -> tuple[str, bool]:
    text = body.decode("utf-8", errors="replace").replace("\x00", "")
    return text[:MAX_FTS_CHARS], len(text) > MAX_FTS_CHARS


def _index_blob(conn: sqlite3.Connection, digest: str, body: bytes) -> None:
    text, truncated = _fts_text(body)
    assert (rowid := conn.execute("INSERT INTO chunks_fts(rowid,text) VALUES (NULL,?)", (text,)).lastrowid) is not None
    conn.execute("UPDATE blobs SET fts_rowid=?, fts_truncated=? WHERE digest=?", (rowid, truncated, digest))


def _insert_blob(conn: sqlite3.Connection, trie: _Trie, body: bytes) -> str:
    assert body
    found = conn.execute("SELECT body,fts_rowid FROM blobs WHERE digest=?", (digest := hashlib.sha256(body).hexdigest(),)).fetchone()
    if found is not None:
        assert bytes(found[0]) == body
        if trie.index_fts and found[1] is None:
            _index_blob(conn, digest, body)
        return digest
    conn.execute("INSERT INTO blobs(digest,body,nbytes) VALUES (?,?,?)", (digest, body, len(body)))
    if trie.index_fts:
        _index_blob(conn, digest, body)
    if len(body) >= MIN_MATCH:
        trie.add(body, digest)
    return digest


def _blob(conn: sqlite3.Connection, digest: str) -> bytes:
    assert (found := conn.execute("SELECT body FROM blobs WHERE digest=?", (digest,)).fetchone()) is not None
    assert hashlib.sha256(bytes(found[0])).hexdigest() == digest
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
        assert (guard := guard + 1) <= len(bares) + 1
        if start + 1 >= len(bares):
            break
        limit, shared_end = min(len(bares[start]), len(bares[start + 1]), MAX_MATCH), 0
        while shared_end < limit and bares[start][shared_end] == bares[start + 1][shared_end]:
            shared_end += 1
        shared, end = bares[start][:shared_end], start + 2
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
        assert (guard := guard + 1) <= len(data) + 1 and len(refs) < MAX_REFS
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
    assert b"".join(parts := data.splitlines(keepends=True) if data else []) == data
    lines = [data] if len(parts) > MAX_STEPS else parts
    _seed(data, lines, conn, trie)
    assert len(steps := [_substitute(line, conn, trie) for line in lines]) <= MAX_STEPS
    return steps


def _concat(conn: sqlite3.Connection, steps: list[list[str]]) -> bytes:
    assert len(steps) <= MAX_STEPS and sum(len(refs) for refs in steps) <= MAX_REFS
    return b"".join(_blob(conn, digest) for refs in steps for digest in refs)


def _summary_mode(base: Path) -> str | None:
    try:
        with (base / "summary.json").open("rb") as stream:
            data = stream.read((1 << 20) + 1)
        summary = json.loads(data) if len(data) <= 1 << 20 else None
    except (OSError, ValueError):
        return None
    mode = summary.get("orchestration_mode", summary.get("mode")) if isinstance(summary, dict) else None
    return mode if isinstance(mode, str) and mode else None


def _identity(path: Path, root: Path, head: bytes) -> tuple[str, str, str, str | None]:
    sample, banner = head[:2400], b"mini-swarm" in head[:240]
    if path.name == "trajectory.json":
        seat = "agent" if path.parent.name == "agent" else "main"
        base, transcript_format = (path.parent.parent if path.parent.name == "agent" else path.parent), "harbor"
    elif path.name == "events.jsonl":
        seat, base, transcript_format = "events", path.parent, "events"
    else:
        assert path.name.endswith(".stdout.log")
        seat, base = path.name[: -len(".stdout.log")], path.parent
        if banner:
            transcript_format = "text"
        elif b"item.completed" in sample or b"thread.started" in sample[:400]:
            transcript_format = "codex"
        elif b'"type":"assistant"' in sample or b'"type": "assistant"' in sample:
            transcript_format = "claude"
        else:
            transcript_format = "omp" if sample.lstrip().startswith(b"{") else "text"
    orchestration = _summary_mode(base) or ("mini-swarm" if path.name.endswith(".stdout.log") and banner else None)
    try:
        rel = base.resolve().relative_to(root.resolve())
    except ValueError:
        rel = Path(base.name)
    run_id = base.name if rel.as_posix() in ("", ".") else rel.as_posix()
    assert run_id and seat and transcript_format in ("omp", "claude", "codex", "text", "events", "harbor")
    return run_id, seat, transcript_format, orchestration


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
    pending, scanned = [root], 0
    while pending and len(found) < MAX_FILES:
        assert (scanned := scanned + 1) <= MAX_WALK
        current, children = pending.pop(), []
        for child in current.iterdir():
            children.append(child)
            if len(children) > MAX_DIR_ENTRIES:
                break
        for child in sorted(children, key=lambda item: item.name):
            if child.is_symlink():
                continue
            if child.is_dir() and len(pending) < MAX_WALK:
                pending.append(child)
            elif child.is_file() and len(found) < MAX_FILES and (child.name.endswith(".stdout.log") or child.name in ("events.jsonl", "trajectory.json")):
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


def _write_run(conn: sqlite3.Connection, run_id: str, seat: str, transcript_format: str, orchestration: str | None, path: str, raw: bytes, steps: list[list[str]]) -> None:
    conn.execute("DELETE FROM step_refs WHERE run_id=? AND seat=?", (run_id, seat))
    conn.execute("INSERT INTO transcripts(run_id,seat,transcript_format,orchestration_mode,path,raw_bytes,sha256) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(run_id,seat) DO UPDATE SET transcript_format=excluded.transcript_format, orchestration_mode=excluded.orchestration_mode, path=excluded.path, raw_bytes=excluded.raw_bytes, sha256=excluded.sha256",
        (run_id, seat, transcript_format, orchestration, path, len(raw), hashlib.sha256(raw).hexdigest()))
    assert len(steps) <= MAX_STEPS and sum(len(refs) for refs in steps) <= MAX_REFS
    assert all(len(digest) == 64 for refs in steps for digest in refs)
    rows = ((run_id, seat, step_idx, ref_idx, digest) for step_idx, refs in enumerate(steps) for ref_idx, digest in enumerate(refs))
    conn.executemany("INSERT INTO step_refs(run_id,seat,step_idx,ref_idx,digest) VALUES (?,?,?,?,?)", rows)


def _gc(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT fts_rowid,body FROM blobs WHERE digest NOT IN (SELECT digest FROM step_refs)").fetchall()
    assert len(rows) <= MAX_TRIE_BLOBS + MAX_FILES
    for rowid, body in rows:
        if rowid is not None:
            conn.execute("INSERT INTO chunks_fts(chunks_fts,rowid,text) VALUES ('delete',?,?)", (rowid, _fts_text(bytes(body))[0]))
    conn.execute("DELETE FROM blobs WHERE digest NOT IN (SELECT digest FROM step_refs)")


def _stats_from(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = [conn.execute(sql).fetchone() for sql in (
        "SELECT COALESCE(SUM(raw_bytes),0) FROM transcripts", "SELECT COALESCE(SUM(nbytes),0) FROM blobs",
        "SELECT COUNT(*) FROM blobs", "SELECT COUNT(*) FROM step_refs", "SELECT COUNT(*) FROM blobs WHERE fts_rowid IS NOT NULL",
        "SELECT COUNT(*) FROM blobs WHERE fts_truncated")]
    assert all(row is not None for row in rows)
    raw, dedup, unique, refs, indexed, truncated = (int(row[0]) for row in rows)
    physical = int(conn.execute("PRAGMA page_count").fetchone()[0]) * int(conn.execute("PRAGMA page_size").fetchone()[0])
    assert raw >= dedup >= 0 and refs >= unique >= indexed >= truncated >= 0 and physical >= 0
    result = {"raw_bytes": raw, "dedup_bytes": dedup, "payload_dedup_ratio": round(raw / dedup, 6) if dedup else 1.0,
        "physical_db_bytes": physical, "unique_blocks": unique, "total_refs": refs, "indexed_blocks": indexed, "truncated_index_blocks": truncated}
    assert tuple(result) == STATS_KEYS
    return result


def _ingest(db_path: Path, root: Path, files: list[Path], index_fts: bool) -> dict[str, Any]:
    assert len(files) <= MAX_FILES and type(index_fts) is bool
    with closing(_connect(db_path)) as conn, conn:
        missing = conn.execute("SELECT digest,body FROM blobs WHERE fts_rowid IS NULL LIMIT ?", (MAX_REFS,)).fetchall() if index_fts else ()
        for digest, body in missing:
            _index_blob(conn, str(digest), bytes(body))
        trie = _Trie(index_fts)
        for digest, body in conn.execute("SELECT digest,body FROM blobs WHERE nbytes>=? ORDER BY nbytes DESC LIMIT ?", (MIN_MATCH, MAX_TRIE_BLOBS)):
            trie.add(bytes(body), str(digest))
            if trie.stored >= MAX_TRIE_BYTES:
                break
        for path in files:
            data = _read_limited(path)
            run_id, seat, transcript_format, orchestration = _identity(path, root, data[:2400])
            if conn.execute("SELECT sha256,path,transcript_format,orchestration_mode FROM transcripts WHERE run_id=? AND seat=?", (run_id, seat)).fetchone() == (hashlib.sha256(data).hexdigest(), str(path), transcript_format, orchestration):
                continue
            steps = _encode(data, conn, trie)
            assert _concat(conn, steps) == data
            _write_run(conn, run_id, seat, transcript_format, orchestration, str(path), data, steps)
        _gc(conn)
        stats = _stats_from(conn)
    stats["files"] = len(files)
    return stats


def ingest_path(db_path: Path, source: Path, index_fts: bool = True) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(source, Path) and type(index_fts) is bool
    return _ingest(db_path, source if source.is_dir() else source.parent, _discover(source), index_fts)


def store_stats(db_path: Path) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    with closing(_readonly(db_path)) as conn:
        return _stats_from(conn)


def transcripts_for_run_key(cas_db: Path, run_key: str) -> list[dict[str, Any]]:
    assert isinstance(cas_db, Path) and run_key
    with closing(_readonly(cas_db)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT m.run_id,m.seat,m.event_head,m.source_sha256,t.transcript_format,t.orchestration_mode,t.path,t.raw_bytes,t.sha256 FROM run_map m JOIN transcripts t USING(run_id,seat) WHERE m.run_key=? ORDER BY m.run_id,m.seat LIMIT ?", (run_key, MAX_FILES))]


def run_key_for(cas_db: Path, run_id: str, seat: str) -> str | None:
    assert isinstance(cas_db, Path) and run_id and seat
    with closing(_readonly(cas_db)) as conn:
        found = conn.execute("SELECT run_key FROM run_map WHERE run_id=? AND seat=? LIMIT 1", (run_id, seat)).fetchone()
        return str(found[0]) if found is not None else None


def ingest_warehouse(cas_db: Path, warehouse_db: Path, target: Path, index_fts: bool = True) -> dict[str, Any]:
    assert isinstance(cas_db, Path) and isinstance(warehouse_db, Path) and isinstance(target, Path) and type(index_fts) is bool
    assert cas_db.resolve() != warehouse_db.resolve()
    stats = ingest_path(cas_db, target, index_fts)
    with closing(_readonly(warehouse_db)) as conn:
        runs = conn.execute("SELECT run_key,run_id,wal_head,path FROM runs ORDER BY run_key LIMIT ?", (MAX_FILES,)).fetchall()
    mapped_runs = mapped_transcripts = 0
    with closing(_connect(cas_db)) as conn, conn:
        transcripts = conn.execute("SELECT run_id,seat,path,sha256 FROM transcripts ORDER BY run_id,seat LIMIT ?", (MAX_FILES,)).fetchall()
        for run_key, _warehouse_run_id, event_head, run_path in runs:
            conn.execute("DELETE FROM run_map WHERE run_key=?", (run_key,))
            base = Path(run_path).resolve() if isinstance(run_path, str) and run_path else None
            matches = [row for row in transcripts if base is not None and Path(str(row[2])).resolve().is_relative_to(base)]
            assert len(matches) <= MAX_FILES
            conn.executemany("INSERT INTO run_map(run_key,run_id,seat,event_head,source_sha256) VALUES (?,?,?,?,?)", ((run_key, run_id, seat, event_head, sha256) for run_id, seat, _path, sha256 in matches))
            mapped_runs, mapped_transcripts = mapped_runs + bool(matches), mapped_transcripts + len(matches)
    assert 0 <= mapped_runs <= len(runs) and 0 <= mapped_transcripts <= len(runs) * len(transcripts)
    return stats | {"cas_db": str(cas_db), "mapped_runs": mapped_runs, "mapped_transcripts": mapped_transcripts}


def reconstruct(db_path: Path, run_id: str, seat: str) -> bytes:
    assert isinstance(db_path, Path) and run_id and seat
    with closing(_readonly(db_path)) as conn:
        found = conn.execute("SELECT raw_bytes,sha256 FROM transcripts WHERE run_id=? AND seat=?", (run_id, seat)).fetchone()
        if found is None:
            raise ValueError(f"missing transcript: {run_id}/{seat}")
        rows = conn.execute("SELECT digest FROM step_refs WHERE run_id=? AND seat=? ORDER BY step_idx,ref_idx", (run_id, seat)).fetchall()
        assert len(rows) <= MAX_REFS
        out = b"".join(_blob(conn, digest) for (digest,) in rows)
        assert len(out) == int(found[0]) <= MAX_FILE_BYTES and hashlib.sha256(out).hexdigest() == found[1]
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
        if conn.execute("SELECT 1 FROM blobs WHERE fts_rowid IS NOT NULL LIMIT 1").fetchone() is None:
            raise ValueError("search index is empty; ingest without --no-fts")
        rows, hits = conn.execute("SELECT b.digest FROM chunks_fts JOIN blobs b ON b.fts_rowid=chunks_fts.rowid WHERE chunks_fts MATCH ? LIMIT ?", (_fts_query(query), MAX_SEARCH)).fetchall(), []
        for digest in sorted({str(row[0]) for row in rows}):
            refs = conn.execute("SELECT run_id,seat,step_idx FROM step_refs WHERE digest=? ORDER BY run_id,seat,step_idx LIMIT ?", (digest, limit)).fetchall()
            hits.extend({"run_id": run_id, "seat": seat, "step_idx": int(step_idx), "digest": digest} for run_id, seat, step_idx in refs)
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
        return "\n".join([f"hits: {len(report)}", *(f"{hit['run_id']} {hit['seat']} {hit['step_idx']} {hit['digest']}" for hit in report)])
    return "\n".join((f"run_id: {report['run_id']}", f"seat: {report['seat']}", f"byte_count: {report['byte_count']}",
        f"sha256: {report['sha256']}", f"truncated: {report['truncated']}", "transcript:", report["text"]))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.cas_store")
    sub = parser.add_subparsers(dest="command", required=True)
    specs = (("ingest", (("--source", Path),)), ("stats", ()), ("search", (("--query", str), ("--limit", int))),
             ("show", (("--run-id", str), ("--seat", str))))
    for name, extras in specs:
        cmd = sub.add_parser(name)
        cmd.add_argument("--db", type=Path, required=True)
        cmd.add_argument("--json", action="store_true")
        if name == "ingest":
            cmd.add_argument("--no-fts", action="store_true")
        for flag, kind in extras:
            options: dict[str, Any] = {"default": 25} if flag == "--limit" else {"required": True}
            cmd.add_argument(flag, type=kind, **options)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = (parser := build_parser()).parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "ingest":
            report: Any = ingest_path(args.db, args.source, index_fts=not args.no_fts)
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


def _dst_output(call: Any) -> str:
    with redirect_stdout(StringIO()) as output:
        assert call() == 0
    return output.getvalue()


def _dst_line(row: dict[str, Any]) -> bytes:
    return json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _dst_formats(root: Path) -> dict[tuple[str, str], bytes]:
    specs = (("omp", "solo", "omp/solo.stdout.log", _dst_line({"message": {"content": "checking", "role": "assistant"}, "type": "message_end"})), ("claude", "solo", "claude/solo.stdout.log", _dst_line({"message": {"content": [{"text": "Running the tests.", "type": "text"}]}, "type": "assistant"})),
        ("codex", "solo", "codex/solo.stdout.log", _dst_line({"item": {"text": "Done.", "type": "agent_message"}, "type": "item.completed"})), ("swarm", "a", "swarm/a.stdout.log", "\u256d mini-swarm \u256e\n\nstep 1 of 3\n".encode()),
        ("ev", "events", "ev/events.jsonl", b"".join(_dst_line({"data": {"text": "hello"}, "kind": "note", "seat": "a", "seq": seq, "ts": float(seq)}) for seq in (1, 2, 3))), ("job/trial", "agent", "job/trial/agent/trajectory.json", _dst_line({"steps": [{"message": "fix harbor bug needleharbor", "source": "user", "step_id": 1}]})))
    files: dict[tuple[str, str], bytes] = {}
    for run_id, seat, rel, data in specs:
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        files[(run_id, seat)] = data
    (root / "omp/summary.json").write_text('{"orchestration_mode":"mini-swarm"}', encoding="utf-8")
    return files


def _dst_history() -> bytes:
    shared = b"SYSTEM needlecas " + b"P" * 4096
    return b"".join(shared + f" turn {index} tail".encode() + b"\n" for index in range(8))


def _dst_roundtrip(root: Path) -> None:
    expected, db = _dst_formats(root), root / "cas.db"
    report = ingest_path(db, root)
    assert report["files"] == len(expected)
    assert all(reconstruct(db, run_id, seat) == data for (run_id, seat), data in expected.items())
    with closing(_readonly(db)) as conn:
        identities = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute("SELECT run_id,seat,transcript_format,orchestration_mode FROM transcripts")}
    assert identities == {("omp", "solo"): ("omp", "mini-swarm"), ("claude", "solo"): ("claude", None),
        ("codex", "solo"): ("codex", None), ("swarm", "a"): ("text", "mini-swarm"),
        ("ev", "events"): ("events", None), ("job/trial", "agent"): ("harbor", None)}
    assert ingest_path(db, root) == report
    _ingest(root / "reversed.db", root, list(reversed(_discover(root))), True)
    assert all(reconstruct(root / "reversed.db", run_id, seat) == data for (run_id, seat), data in expected.items())


def _dst_cli(root: Path) -> None:
    payload, folder, db, plain = _dst_history(), root / "hist", root / "cas.db", root / "plain.db"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "solo.stdout.log").write_bytes(payload)
    report = json.loads(_dst_output(lambda: main(["ingest", "--db", str(db), "--source", str(folder), "--json"])))
    assert report["payload_dedup_ratio"] > 5 and report == ingest_path(db, folder) == store_stats(db) | {"files": 1}
    assert report["raw_bytes"] > report["dedup_bytes"] and report["total_refs"] >= report["unique_blocks"] > 0
    assert reconstruct(db, "hist", "solo") == payload and ingest_path(root / "other.db", folder) == report
    assert "raw_bytes:" in (stats_text := _dst_output(lambda: main(["stats", "--db", str(db)]))) and "physical_db_bytes:" in stats_text
    assert (hits := json.loads(_dst_output(lambda: main(["search", "--db", str(db), "--query", "needlecas", "--json"]))))
    assert hits[0]["seat"] == "solo" and search_chunks(db, "absenttokenzz") == []
    show_text, shown = _dst_output(lambda: main(["show", "--db", str(db), "--run-id", "hist", "--seat", "solo"])), show_transcript(db, "hist", "solo")
    assert "needlecas" in show_text and shown["byte_count"] == len(payload) and shown["sha256"] == hashlib.sha256(payload).hexdigest()
    nofts = json.loads(_dst_output(lambda: main(["ingest", "--db", str(plain), "--source", str(folder), "--no-fts", "--json"])))
    assert nofts["indexed_blocks"] == 0 and nofts["physical_db_bytes"] < report["physical_db_bytes"]
    long_dir, long_db = root / "long", root / "long.db"
    long_dir.mkdir()
    (long_dir / "solo.stdout.log").write_bytes(b"start\n" + b"padding\n" * 1200 + b"terminal lastneedle\n")
    assert ingest_path(long_db, long_dir)["truncated_index_blocks"] == 0 and search_chunks(long_db, "lastneedle")
    bad_argv = (["search", "--db", str(db), "--query", "needlecas", "--limit", "0"],
                ["ingest", "--db", str(db), "--source", str(root / "missing")], ["search", "--db", str(plain), "--query", "needlecas"])
    for argv in bad_argv:
        captured = StringIO()
        try:
            with redirect_stderr(captured), redirect_stdout(StringIO()):
                main(argv)
        except SystemExit as exc:
            assert exc.code == 2 and "Traceback" not in captured.getvalue()
        else:
            raise AssertionError(argv)
    assert (filled := ingest_path(plain, folder))["indexed_blocks"] == filled["unique_blocks"] and search_chunks(plain, "needlecas")


def _dst_refuses(call: Any) -> None:
    try:
        call()
    except ValueError:
        return
    raise AssertionError("database collision was accepted")


def _dst_view(run: Path, stats: dict[str, Any]) -> None:
    from . import _view_html, view
    before = _view_html.render(report := view.view([run]))
    assert "blame b-" not in before and "CAS storage" not in before
    report["runs"][0]["replay_blame"] = [{"seat": "a", "label": "capability"}, {"seat": "<script>x</script>", "label": "bogus"}]
    report["cas_stats"] = stats
    rendered, text = _view_html.render(report), _view_html.render_text(report)
    assert 'class="blame b-capability"' in rendered and "b-unmeasured" in rendered
    assert 'aria-label="CAS storage"' in rendered and "Payload dedup ratio" in rendered and "<script>x</script>" not in rendered
    assert "replay blame:" in text and "storage: payload dedup" in text


def _dst_bridge(root: Path) -> None:
    from . import store, view
    runs, warehouse, cas = root / "runs", root / "warehouse.db", root / "cas.db"
    run = view.sample_run(runs / "demo")
    argv = ["ingest", str(runs), "--db", str(warehouse), "--cas-db", str(cas)]
    stats = (first := json.loads(_dst_output(lambda: store.main(argv))))["cas"]
    assert stats["payload_dedup_ratio"] >= 1 and stats["physical_db_bytes"] > 0 and stats["mapped_runs"] == 1
    assert (key := run_key_for(cas, "demo", "a")) is not None
    assert (rows := transcripts_for_run_key(cas, key)) and stats["mapped_transcripts"] == len(rows) == 3
    assert all(run_key_for(cas, row["run_id"], row["seat"]) == key and
        row["source_sha256"] == hashlib.sha256(reconstruct(cas, row["run_id"], row["seat"])).hexdigest() for row in rows)
    assert json.loads(_dst_output(lambda: store.main(argv))) == first
    _dst_refuses(lambda: _connect(warehouse))
    _dst_refuses(lambda: store.ingest_path(cas, runs))
    before, plain = set(root.rglob("*.db")), root / "plain-warehouse.db"
    assert "cas" not in (plain_json := json.loads(_dst_output(lambda: store.main(["ingest", str(runs), "--db", str(plain)]))))
    assert set(root.rglob("*.db")) == before | {plain} and plain_json["runs_ingested"] == 1
    _dst_view(run, stats)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_roundtrip(root / "roundtrip")
    _dst_cli(root / "cli")
    _dst_bridge(root / "bridge")


if __name__ == "__main__":
    raise SystemExit(main())
