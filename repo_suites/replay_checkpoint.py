from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .rt_common import (
    GENESIS,
    MAX_ROWS,
    ZERO_SHA,
    canon,
    git_env,
    make_row,
    normalize_claim,
    read_chain,
    run_git,
)
from .rt_coord import Coord

SCHEMA, MAIN = 1, "refs/heads/main"
HEX40, MSG_ID = re.compile(r"[0-9a-f]{40}\Z"), re.compile(r"m[1-9][0-9]{0,8}\Z")
MAX_CHUNKS, MAX_TREE_FILES, MAX_SEATS, MAX_SWAP_FILES, MAX_TEXT, MAX_MESSAGE_BYTES = 4096, 20_000, 256, 256, 1 << 20, 8192
COORD_FIELDS = {"send": ("id", "to", "kind", "text"), "recv": ("ids",), "claim": ("path",), "release": ("path",),
                "reserve": ("path", "for"), "task_add": ("id", "needs", "owner"), "task_claim": ("id",),
                "task_done": ("id", "from", "result")}
IV_KEYS = {"swap_commit": ({"seat", "files"}, {"message", "mode"}), "inject_message": ({"from", "to", "text"}, {"msg_kind"}),
           "drop_message": (set(), {"id"}), "mute_seat": ({"seat"}, set())}
Entry = tuple[int | None, float, str, str | None, dict[str, Any]]
Row = dict[str, Any]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for _ in range(MAX_CHUNKS):
            chunk = handle.read(1 << 20)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)
    raise ValueError(f"file exceeds {MAX_CHUNKS} MiB: {path}")


def load_run(run_dir: Path) -> dict[str, Any]:
    assert isinstance(run_dir, Path)
    if not run_dir.is_dir():
        raise ValueError(f"run directory not found: {run_dir}")
    events = run_dir / "events.jsonl"
    rows, error = read_chain(events)
    if error or not rows:
        raise ValueError(f"events.jsonl hash chain invalid: {error or 'empty'}")
    bundle = run_dir / "repo.bundle"
    if bundle.is_symlink() or not bundle.is_file():
        raise ValueError("repo.bundle missing or not a regular file")
    summary = run_dir / "summary.json"
    summary_sha = None
    if summary.exists() or summary.is_symlink():
        if summary.is_symlink() or not summary.is_file():
            raise ValueError("summary.json is not a regular file")
        json.loads(summary.read_text(encoding="utf-8"))
        summary_sha = file_sha256(summary)
    assert 0 < len(rows) <= MAX_ROWS
    source = {"run": str(run_dir.resolve()), "rows": len(rows), "head": rows[-1]["entry_hash"],
              "events_sha256": file_sha256(events), "bundle_sha256": file_sha256(bundle), "summary_sha256": summary_sha}
    return {"rows": rows, "bundle": bundle.resolve(), "source": source}


def _fresh_out(run_dir: Path, out_dir: Path) -> Path:
    out, source = out_dir.resolve(), run_dir.resolve()
    if out.is_relative_to(source) or source.is_relative_to(out):
        raise ValueError("--out must not overlap the run directory")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError(f"--out must be absent or an empty directory: {out_dir}")
    out.mkdir(parents=True, exist_ok=True)
    return out


def write_rows(path: Path, rows: Sequence[Row]) -> None:
    path.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8", newline="\n")


def _git(git_dir: Path, args: Sequence[str], data: bytes | None = None, env: Mapping[str, str] | None = None) -> str:
    return run_git(["--git-dir", str(git_dir), *args], data=data, env=env).stdout.decode("utf-8")


def _import_bundle(bundle: Path, target: Path, bare: bool) -> Path:
    run_git(["init", "-q", "-b", "main", *(["--bare"] if bare else []), str(target)])
    git_dir = target if bare else target / ".git"
    _git(git_dir, ["fetch", "-q", "--no-tags", str(bundle), "+refs/*:refs/source/*"])
    return git_dir


def _has_commit(git_dir: Path, sha: str) -> bool:
    if not HEX40.fullmatch(sha):
        return False
    return run_git(["--git-dir", str(git_dir), "cat-file", "-e", sha + "^{commit}"], check=False).returncode == 0


def _tree(git_dir: Path, commit: str) -> dict[str, str]:
    entries = [item for item in _git(git_dir, ["ls-tree", "-r", "-z", "--full-tree", commit]).split("\0") if item]
    if len(entries) > MAX_TREE_FILES:
        raise ValueError(f"tree exceeds {MAX_TREE_FILES} files")
    tree = {}
    for item in entries:
        meta, path = item.split("\t", 1)
        tree[path] = meta.split(" ")[2]
    return tree


def _push_fields(row: Mapping[str, Any]) -> tuple[str, str, str]:
    data = row["data"]
    ref, old, new = data.get("ref"), data.get("old"), data.get("new")
    if not (isinstance(ref, str) and ref.startswith("refs/") and isinstance(old, str) and isinstance(new, str)
            and HEX40.fullmatch(old) and HEX40.fullmatch(new)):
        raise ValueError(f"seq {row['seq']}: malformed push event")
    return ref, old, new


def run_seats(rows: Sequence[Row]) -> list[str]:
    seats: set[str] = set()
    for row in rows:
        data = row["data"]
        if row["kind"] == "world_started" and isinstance(data.get("seats"), list):
            seats.update(seat for seat in data["seats"] if isinstance(seat, str))
        if isinstance(row["seat"], str):
            seats.add(row["seat"])
        if row["kind"] == "send" and isinstance(data.get("to"), str):
            seats.add(data["to"])
    if len(seats) > MAX_SEATS:
        raise ValueError(f"run has more than {MAX_SEATS} seats")
    return sorted(seats)


def _base_commit(rows: Sequence[Row], git_dir: Path) -> str:
    base = ""
    for row in rows:
        data = row["data"]
        if row["kind"] == "world_started" and isinstance(data.get("base"), str) and HEX40.fullmatch(data["base"]):
            base = data["base"]
            break
        if row["kind"] == "push" and _push_fields(row)[0] == MAIN and data["old"] != ZERO_SHA:
            base = data["old"]
            break
    if not base:
        roots = sorted(set(_git(git_dir, ["rev-list", "--max-parents=0", "--all"]).split()))
        base = roots[0] if len(roots) == 1 else ""
    if not _has_commit(git_dir, base):
        raise ValueError("cannot determine a base commit present in repo.bundle")
    return base


def _check_coord_row(coord: Coord, row: Row) -> None:
    fields = COORD_FIELDS.get(row["kind"])
    if fields is None:
        return
    data, kind = row["data"], row["kind"]
    valid = all(key in data for key in fields)
    if valid and kind == "send":
        valid = isinstance(data["id"], str) and bool(MSG_ID.fullmatch(data["id"])) and data["to"] in coord.inbox
    elif valid and kind in ("task_claim", "task_done"):
        valid = isinstance(data["id"], str) and data["id"] in coord.tasks
    elif valid and kind == "task_add":
        valid = isinstance(data["id"], str) and isinstance(data["needs"], list)
    elif valid and kind == "recv":
        valid = isinstance(data["ids"], list) and all(isinstance(item, str) for item in data["ids"])
    if kind in ("recv", "claim", "release") and not isinstance(row["seat"], str):
        valid = False
    if not valid:
        raise ValueError(f"seq {row['seq']}: malformed {kind} event")


def _msg_order(message: Mapping[str, Any]) -> int:
    return int(message["id"][1:])


def replay_state(rows: Sequence[Row], base: str, seats: Sequence[str]) -> dict[str, Any]:
    assert HEX40.fullmatch(base) and len(rows) <= MAX_ROWS and len(seats) <= MAX_SEATS
    coord = Coord({"seats": list(seats)})
    refs = {MAIN: base}
    sent: dict[str, dict[str, Any]] = {}
    delivered: list[dict[str, Any]] = []
    for row in rows:
        if row["kind"] == "push":
            ref, _old, new = _push_fields(row)
            refs.pop(ref, None) if new == ZERO_SHA else refs.__setitem__(ref, new)
            continue
        _check_coord_row(coord, row)
        coord.apply(row)
        data = row["data"]
        if row["kind"] == "send":
            sent[data["id"]] = dict(coord.inbox[data["to"]][-1])
        elif row["kind"] == "recv":
            delivered.extend({**sent[mid], "read_seq": row["seq"]} for mid in data["ids"]
                             if mid in sent and sent[mid]["to"] == row["seat"])
    pending = sorted((dict(message) for box in coord.inbox.values() for message in box), key=_msg_order)
    view = coord.claims_view()
    assert len(pending) <= len(sent) and len(delivered) <= len(sent)
    return {"seq": rows[-1]["seq"] if rows else 0, "refs": dict(sorted(refs.items())), "claims": view["claims"],
            "reservations": view["reservations"], "tasks": [dict(coord.tasks[key]) for key in sorted(coord.tasks)],
            "delivered": sorted(delivered, key=_msg_order), "pending": pending}


def checkpoint_at(run_dir: Path, out_dir: Path, seq: int) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and isinstance(out_dir, Path)
    run = load_run(run_dir)
    rows = run["rows"]
    if type(seq) is not int or not 0 <= seq <= len(rows):
        raise ValueError(f"seq must be an integer in 0..{len(rows)}")
    out = _fresh_out(run_dir, out_dir)
    git_dir = _import_bundle(run["bundle"], out / "repo", bare=False)
    base = _base_commit(rows, git_dir)
    state = replay_state(rows[:seq], base, run_seats(rows))
    commit = state["refs"].get(MAIN, "")
    if not _has_commit(git_dir, commit):
        raise ValueError(f"main commit at seq {seq} is missing from repo.bundle")
    run_git(["-C", str(out / "repo"), "checkout", "-q", "-B", "checkpoint", commit])
    write_rows(out / "events.jsonl", rows[:seq])
    head = rows[seq - 1]["entry_hash"] if seq else GENESIS
    manifest = {"schema": SCHEMA, "kind": "checkpoint", "source": run["source"], "base": base, "commit": commit,
                "head": head, "tree": _tree(git_dir, commit), **state}
    (out / "checkpoint.json").write_text(canon(manifest) + "\n", encoding="utf-8")
    assert manifest["seq"] == seq and read_chain(out / "events.jsonl") == (rows[:seq], "")
    return manifest


def _swap_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    files, mode, message = raw["files"], raw.get("mode", "overlay"), raw.get("message", "")
    if not isinstance(files, dict) or not 0 < len(files) <= MAX_SWAP_FILES:
        raise ValueError(f"swap_commit files must map 1..{MAX_SWAP_FILES} paths to text or null")
    for path, text in files.items():
        if normalize_claim(path) != path or path.endswith("/"):
            raise ValueError(f"swap_commit bad path: {path!r}")
        if text is not None and (not isinstance(text, str) or len(text) > MAX_TEXT):
            raise ValueError(f"swap_commit bad text for {path}")
    if mode not in ("overlay", "replace") or not isinstance(message, str) or len(message) > 4096:
        raise ValueError("swap_commit mode must be overlay or replace and message a short string")
    return {"files": dict(sorted(files.items())), "mode": mode, "message": message}


def _inject_fields(raw: Mapping[str, Any], rows: Sequence[Row], seats: Sequence[str]) -> dict[str, Any]:
    sender, target, text, msg_kind = raw["from"], raw["to"], raw["text"], raw.get("msg_kind", "note")
    if sender not in seats or target not in seats or sender == target:
        raise ValueError("inject_message needs two distinct known seats")
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError(f"inject_message text must be a string of at most {MAX_MESSAGE_BYTES} bytes")
    if not isinstance(msg_kind, str) or not 0 < len(msg_kind) <= 32:
        raise ValueError("inject_message msg_kind must be 1..32 characters")
    ids = [_msg_order(row["data"]) for row in rows if row["kind"] == "send" and MSG_ID.fullmatch(str(row["data"].get("id")))]
    return {"msg_kind": msg_kind, "id": f"m{max(ids, default=0) + 1}"}


def _intervention(raw: Any, rows: Sequence[Row], seq: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("kind") not in IV_KEYS:
        raise ValueError(f"intervention kind must be one of {', '.join(sorted(IV_KEYS))}")
    kind = raw["kind"]
    required, optional = IV_KEYS[kind]
    if not required <= set(raw) or set(raw) - required - optional - {"kind"}:
        raise ValueError(f"{kind} requires {sorted(required)} and allows {sorted(optional)}")
    limit = len(rows) + (kind == "inject_message")
    if type(seq) is not int or not 1 <= seq <= limit:
        raise ValueError(f"seq must be an integer in 1..{limit}")
    iv = dict(raw)
    if "seat" in iv and iv["seat"] not in run_seats(rows):
        raise ValueError(f"unknown seat: {iv['seat']!r}")
    if kind == "swap_commit":
        iv.update(_swap_fields(raw))
    elif kind == "inject_message":
        iv.update(_inject_fields(raw, rows, run_seats(rows)))
    elif kind == "drop_message":
        row = rows[seq - 1]
        if row["kind"] != "send" or raw.get("id", row["data"].get("id")) != row["data"].get("id"):
            raise ValueError(f"drop_message: seq {seq} is not the matching send event")
        iv["id"] = row["data"]["id"]
    return iv


def _plan(rows: Sequence[Row], seq: int, iv: Mapping[str, Any]) -> tuple[int, list[tuple[int | None, Row, bool]]]:
    kind = iv["kind"]
    keep = seq if kind == "mute_seat" else seq - 1
    plan: list[tuple[int | None, Row, bool]] = [(row["seq"], row, True) for row in rows[:keep]]
    if kind == "inject_message":
        data = {"id": iv["id"], "to": iv["to"], "kind": iv["msg_kind"], "text": iv["text"]}
        plan.append((None, {"ts": rows[max(seq - 2, 0)]["ts"], "kind": "send", "seat": iv["from"], "data": data}, True))
    hidden: set[str] = set()
    for row in rows[keep:]:
        drop = row["seq"] == seq if kind == "drop_message" else kind == "mute_seat" and row["seat"] == iv["seat"]
        if drop and row["kind"] == "send":
            hidden.add(row["data"]["id"])
        fork_row: Row = row
        if not drop and row["kind"] == "recv" and hidden.intersection(row["data"]["ids"]):
            ids = [mid for mid in row["data"]["ids"] if mid not in hidden]
            drop = not ids
            fork_row = {**row, "data": {**row["data"], "ids": ids}}
        plan.append((row["seq"], fork_row, not drop))
    assert len(plan) <= len(rows) + 1
    return keep, plan


def _diff_entries(git_dir: Path, start: str, new: str) -> list[str]:
    raw = _git(git_dir, ["diff-tree", "-r", "-z", "--no-renames", start, new]).split("\0")
    if len(raw) > 2 * MAX_TREE_FILES + 1:
        raise ValueError(f"push diff exceeds {MAX_TREE_FILES} paths")
    lines = []
    for index in range(0, len(raw) - 1, 2):
        meta, path = raw[index].lstrip(":").split(" "), raw[index + 1]
        lines.append(f"0 {ZERO_SHA}\t{path}" if meta[4] == "D" else f"{meta[1]} {meta[3]}\t{path}")
    return lines


def _replay_commit(git_dir: Path, push: tuple[str, str, str], overlay: Mapping[str, str | None], iv: Mapping[str, Any]) -> str:
    start, new, parent = push
    seat = str(iv.get("author") or "rs-replay")
    env = git_env(seat, f"{seat}@repo-suites.invalid")
    index = git_dir / "replay.index"
    index_env = {**env, "GIT_INDEX_FILE": str(index)}
    _git(git_dir, ["read-tree", parent], env=index_env)
    lines = [] if overlay and iv.get("mode") == "replace" else _diff_entries(git_dir, start, new)
    for path, text in sorted(overlay.items()):
        blob = _git(git_dir, ["hash-object", "-w", "--stdin"], data=text.encode("utf-8")).strip() if text is not None else ""
        lines.append(f"100644 {blob}\t{path}" if blob else f"0 {ZERO_SHA}\t{path}")
    if lines:
        _git(git_dir, ["update-index", "-z", "--index-info"], data="".join(line + "\0" for line in lines).encode("utf-8"), env=index_env)
    tree = _git(git_dir, ["write-tree"], env=index_env).strip()
    index.unlink()
    message = str(iv.get("message") or "") if overlay else ""
    message = message or _git(git_dir, ["log", "-1", "--format=%B", new]).strip() or "replay"
    commit = _git(git_dir, ["commit-tree", tree, "-p", parent, "-m", message], env=env).strip()
    assert HEX40.fullmatch(commit), commit
    return commit


def _fork_push(git_dir: Path, orig: int | None, row: Row, kept: bool, ctx: dict[str, Any]) -> dict[str, Any]:
    ref, old, new = _push_fields(row)
    mapping: dict[str, str] = ctx["mapping"]
    start = ctx["base"] if old == ZERO_SHA else old
    parent = mapping.get(start, start)
    if not kept:
        ctx["touched"] = True
        if new != ZERO_SHA:
            mapping[new] = parent
        return row["data"]
    if new != ZERO_SHA and (orig == ctx["target"] or parent != start):
        overlay = ctx["iv"]["files"] if orig == ctx["target"] else {}
        author = {**ctx["iv"], "author": row["seat"]}
        mapping[new] = _replay_commit(git_dir, (start, new, parent), overlay, author)
        ctx["touched"] = True
    old_fork, new_fork = mapping.get(old, old), mapping.get(new, new)
    ctx["refs"].pop(ref, None) if new_fork == ZERO_SHA else ctx["refs"].__setitem__(ref, new_fork)
    if (old_fork, new_fork) == (old, new):
        return row["data"]
    names = _git(git_dir, ["diff-tree", "-r", "-z", "--name-only", "--no-renames", parent, new_fork]) if new_fork != ZERO_SHA else ""
    paths = sorted(name for name in names.split("\0") if name) if names else row["data"].get("paths", [])
    return {**row["data"], "old": old_fork, "new": new_fork, "paths": paths}


def _swap_target(plan: Sequence[tuple[int | None, Row, bool]], iv: Mapping[str, Any], seq: int) -> int:
    if iv["kind"] != "swap_commit":
        return 0
    for orig, row, kept in plan:
        is_push = kept and orig is not None and orig >= seq and row["kind"] == "push"
        if is_push and row["seat"] == iv["seat"] and _push_fields(row)[2] != ZERO_SHA:
            return orig
    raise ValueError(f"swap_commit: seat {iv['seat']} has no push at or after seq {seq}")


def _rewrite(git_dir: Path, plan: Sequence[tuple[int | None, Row, bool]], iv: Mapping[str, Any], seq: int, base: str) -> tuple[list[Entry], dict[str, Any]]:
    ctx: dict[str, Any] = {"mapping": {}, "refs": {MAIN: base}, "base": base, "iv": iv, "touched": False,
                           "target": _swap_target(plan, iv, seq)}
    entries: list[Entry] = []
    for orig, row, kept in plan:
        data = row["data"]
        if row["kind"] == "push":
            data = _fork_push(git_dir, orig, row, kept, ctx)
        elif row["kind"] == "task_done" and isinstance(data.get("from"), str):
            data = {**data, "from": ctx["mapping"].get(data["from"], data["from"])}
        elif row["kind"] == "world_closed" and ctx["touched"] and "refs" in data:
            data = {**data, "refs": dict(sorted(ctx["refs"].items()))}
        if kept:
            entries.append((orig, row["ts"], row["kind"], row["seat"], data))
    return entries, ctx


def chain_rows(entries: Sequence[Entry]) -> list[Row]:
    prev, rows = GENESIS, []
    for index, (_orig, ts, kind, seat, data) in enumerate(entries, start=1):
        rows.append(make_row(prev, index, ts, kind, seat, data))
        prev = rows[-1]["entry_hash"]
    assert len(rows) == len(entries) <= MAX_ROWS
    return rows


def _write_bundle(git_dir: Path, refs: Mapping[str, str], target: Path) -> dict[str, str]:
    stale = _git(git_dir, ["for-each-ref", "--format=%(refname)", "refs/source/"]).split()
    commands = [f"delete {ref}" for ref in stale] + [f"update {ref} {sha}" for ref, sha in sorted(refs.items())]
    _git(git_dir, ["update-ref", "--stdin"], data=("\n".join(commands) + "\n").encode("utf-8"))
    run_git(["-c", "pack.threads=1", "--git-dir", str(git_dir), "bundle", "create", str(target), "--all"])
    heads = _git(git_dir, ["bundle", "list-heads", str(target)]).splitlines()
    return dict(sorted((ref, sha) for sha, ref in (line.split(" ", 1) for line in heads)))


def fork_with_intervention(run_dir: Path, out_dir: Path, seq: int, intervention: dict[str, Any]) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and isinstance(out_dir, Path)
    run = load_run(run_dir)
    rows = run["rows"]
    iv = _intervention(intervention, rows, seq)
    out = _fresh_out(run_dir, out_dir)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        git_dir = _import_bundle(run["bundle"], Path(tmp) / "fork.git", bare=True)
        base = _base_commit(rows, git_dir)
        replay_state(rows, base, run_seats(rows))
        keep, plan = _plan(rows, seq, iv)
        entries, ctx = _rewrite(git_dir, plan, iv, seq, base)
        fork_rows = chain_rows(entries)
        assert fork_rows[:keep] == rows[:keep]
        write_rows(out / "events.jsonl", fork_rows)
        heads = _write_bundle(git_dir, ctx["refs"], out / "repo.bundle")
    assert read_chain(out / "events.jsonl") == (fork_rows, "")
    manifest = {
        "schema": SCHEMA, "kind": "fork", "source": run["source"], "seq": seq, "intervention": iv, "base": base,
        "keep_prefix": keep, "rows": len(fork_rows), "head": fork_rows[-1]["entry_hash"] if fork_rows else GENESIS,
        "events_sha256": file_sha256(out / "events.jsonl"),
        "seq_map": [[orig, index] for index, entry in enumerate(entries, start=1) if (orig := entry[0]) is not None],
        "inserted": [index for index, entry in enumerate(entries, start=1) if entry[0] is None],
        "dropped": [orig for orig, _row, kept in plan if not kept],
        "commit_map": {old: new for old, new in sorted(ctx["mapping"].items()) if old != new},
        "refs": dict(sorted(ctx["refs"].items())), "bundle_heads": heads,
    }
    (out / "fork_manifest.json").write_text(canon(manifest) + "\n", encoding="utf-8")
    return manifest


def inspect_run(run_dir: Path) -> dict[str, Any]:
    run = load_run(run_dir)
    rows = run["rows"]
    kinds: dict[str, int] = {}
    for row in rows:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    pushes = [{"seq": row["seq"], "seat": row["seat"], "ref": row["data"].get("ref"), "new": row["data"].get("new")}
              for row in rows if row["kind"] == "push"]
    messages = [{"seq": row["seq"], "id": row["data"].get("id"), "from": row["seat"], "to": row["data"].get("to")}
                for row in rows if row["kind"] == "send"]
    heads = run_git(["bundle", "list-heads", str(run["bundle"])]).stdout.decode("utf-8").splitlines()
    return {"schema": SCHEMA, "kind": "inspect", "source": run["source"], "seats": run_seats(rows),
            "kinds": dict(sorted(kinds.items())), "pushes": pushes, "messages": messages,
            "bundle_heads": dict(sorted((ref, sha) for sha, ref in (line.split(" ", 1) for line in heads)))}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites replay", description="Checkpoint or fork a recorded run from its events.jsonl hash chain and repo.bundle; the run directory is never modified.")
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect", help="verify the hash chain and list pushes, messages and bundle heads")
    checkpoint = sub.add_parser("checkpoint", help="rebuild repo tree, claims, task leases and inboxes at --seq")
    fork = sub.add_parser("fork", help="write a forked events.jsonl, repo.bundle and fork_manifest.json")
    for command in (inspect, checkpoint, fork):
        command.add_argument("run_dir", type=Path)
        command.add_argument("--json", action="store_true")
    for command in (checkpoint, fork):
        command.add_argument("--seq", type=int, required=True)
        command.add_argument("--out", type=Path, required=True)
    fork.add_argument("--intervention", required=True, help="JSON object or @path: swap_commit, inject_message, drop_message or mute_seat")
    return parser


def _human(result: Mapping[str, Any]) -> str:
    lines = [f"{key}: {len(value)} entries" if isinstance(value, (dict, list)) else f"{key}: {value}"
             for key, value in result.items() if key != "source"]
    return "\n".join([f"run: {result['source']['run']}", f"source_head: {result['source']['head']}", *lines])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            result = inspect_run(args.run_dir)
        elif args.command == "checkpoint":
            result = checkpoint_at(args.run_dir, args.out, args.seq)
        else:
            text = args.intervention
            raw = Path(text[1:]).read_text(encoding="utf-8") if text.startswith("@") else text
            result = fork_with_intervention(args.run_dir, args.out, args.seq, json.loads(raw))
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc) or type(exc).__name__)
    print(canon(result) if args.json else _human(result))
    return 0


def run_dst(root: Path) -> None:
    from ._sim_replay import run_scenarios

    assert isinstance(root, Path)
    run_scenarios(root)


if __name__ == "__main__":
    raise SystemExit(main())
