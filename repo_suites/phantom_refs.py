from __future__ import annotations

import argparse
import itertools
import json
import math
import posixpath
import random
import re
import shlex
import statistics
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from . import builder, rt_common, spec, trace_audit
from .rt_common import ZERO_SHA, canon, normalize_claim, read_chain
from .scope_creep import _capture, discover

SCHEMA = 1
MAX_STREAMS, MAX_PUSHES, MAX_PRESENT, MAX_TOKENS = trace_audit.MAX_SOURCES, 4_096, 200_000, 4_096
MAX_SCAN_CHARS, MAX_TOP, MAX_RECOVERY = 1 << 16, 1000, trace_audit.MAX_STEPS
DEFAULT_TOP, DEFAULT_MAX_RATE, DEFAULT_MAX_RECOVERY = 20, 0.25, 5
REPO_ROOT = "/workspace/repo"
EXTENSIONS = frozenset((".py", ".pyi", ".md", ".txt", ".rst", ".json", ".jsonl", ".toml", ".yaml", ".yml", ".cfg", ".ini",
                        ".sh", ".js", ".ts", ".go", ".rs", ".c", ".h", ".sql", ".csv", ".lock", ".html", ".css", ".xml"))
SEPARATORS = frozenset((";", "&&", "||", "|", "&", "(", ")", "|&", ";;"))
REDIRECT_OUT = frozenset((">", ">>", ">|", "&>", "&>>", ">&"))
REDIRECTS = REDIRECT_OUT | {"<", "<<", "<<<", "<<-"}
WRAPPERS = frozenset(("sudo", "env", "timeout", "time", "nohup", "nice", "uv", "run", "exec", "xargs"))
PROBE_VERBS = frozenset(("test", "[", "[[", "ls", "find", "stat", "echo", "printf", "true", "false", "which", "type", "command",
                         "export", "pwd", "exit", "set", "tree", "du", "realpath", "readlink", "basename", "dirname", "apply_patch", "git"))
PATTERN_VERBS = frozenset(("grep", "egrep", "fgrep", "rg", "sed", "awk", "perl", "jq"))
VALUE_FLAGS = frozenset(("-m", "-c", "-k", "-e", "--message", "--regexp", "--include", "--exclude", "-g", "--glob"))
CREATE_VERBS, REMOVE_VERBS = frozenset(("touch", "mkdir", "tee")), frozenset(("rm", "rmdir", "unlink", "git rm"))
SYNC_VERBS = frozenset(("rs sync", "rs clone", "git pull", "git merge", "git rebase", "git clone"))
GIT_AFTER_DASH = frozenset(("git diff", "git log", "git show", "git checkout", "git restore"))
PATH_KEYS = ("path", "file_path", "filePath", "file", "filename", "target_file")
PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.@+/-]+")
COMMENT_RE = re.compile(r"(?:^|\s)#.*")
PATCH_RE = re.compile(r"^\*\*\* (Add File|Delete File|Update File|Move to): (\S+)\s*$", re.MULTILINE)
MISS_RE = re.compile(r"no such file|cannot access|not found|does not exist|cannot open|can't open|enoent", re.I)
MISS = "cat: {}: No such file or directory"
OP_ORDER = {"sync": 0, "ref": 1, "del": 2, "add": 3}
COUNTERS = ("calls", "ref_calls", "refs", "phantom_calls", "phantom_refs", "confirmed_calls", "episodes", "recovered", "unrecovered")
RATES = (("phantom_rate", "phantom_calls", "ref_calls"), ("phantom_ref_rate", "phantom_refs", "refs"), ("recovery_rate", "recovered", "episodes"))
DST_SEEDS, DST_OPS = (2, 5, 13, 31, 71), ("read", "ghost", "json", "create", "patch", "remove", "probe")


class Call(NamedTuple):
    tool: str
    command: str
    output: str
    is_error: bool


Op = tuple[str, str]
Flag = tuple[int, int, bool]
DstCall = tuple[str, dict[str, str], str, bool]
Event = tuple[str, str | None, Mapping[str, Any]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.phantom_refs", description=(
        "Replay each seat's workspace file set and flag tool calls that name absent paths."))
    parser.add_argument("path", type=Path, help="run directory or a directory of runs")
    parser.add_argument("--task", help="report only runs of this task")
    parser.add_argument("--mode", choices=spec.MODES, help="report only runs of this mode")
    parser.add_argument("--seat", help="report only this seat log stem")
    parser.add_argument("--top", type=int, default=DEFAULT_TOP, help=f"phantom calls to list (1 to {MAX_TOP})")
    parser.add_argument("--max-rate", type=float, default=DEFAULT_MAX_RATE,
                        help="largest allowed phantom share of path-naming calls per seat (0 to 1)")
    parser.add_argument("--max-recovery-steps", type=int, default=DEFAULT_MAX_RECOVERY,
                        help="largest allowed tool calls from a phantom to recovery; unrecovered breaches")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a breach or an unmeasured run")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _repo_path(token: str, cwd: str | None, directory: bool = False) -> str | None:
    token = token.split("::", 1)[0]
    if token == REPO_ROOT or token.startswith(REPO_ROOT + "/"):
        rel, base = token[len(REPO_ROOT):].lstrip("/"), ""
    elif cwd is None or not token or token[0] in "/~$-":
        return None
    else:
        rel, base = token, cwd
    stem = rel.rstrip("/")
    named = "/" in stem or posixpath.splitext(stem)[1].lower() in EXTENSIONS
    if not directory and not (PATH_TOKEN_RE.fullmatch(stem) and re.search(r"[A-Za-z]", stem) and named):
        return None
    path = posixpath.normpath(posixpath.join(base, stem)) if stem else "."
    if path == ".." or path.startswith("../") or path.split("/")[0] == ".git":
        return None
    return ("" if directory else None) if path == "." else path


def _segments(script: str) -> list[list[str]]:
    text = " ; ".join(COMMENT_RE.sub("", line) for line in script.splitlines())
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        tokens = list(itertools.islice(lexer, MAX_TOKENS))
    except ValueError:
        tokens = text.split()[:MAX_TOKENS]
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in SEPARATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _words(tokens: Sequence[str]) -> tuple[list[str], list[Op]]:
    words, ops, pending = list[str](), list[Op](), ""
    for token in tokens:
        if pending:
            ops.extend([("add", token)] if pending in REDIRECT_OUT else [("ref", token)] if pending == "<" else [])
            pending = ""
        elif token in REDIRECTS:
            pending = token
        else:
            words.append(token)
    start = next((index for index, word in enumerate(words) if not (word in WRAPPERS or "=" in word or word.isdigit())), len(words))
    return words[start:], ops


def _positionals(verb: str, args: Sequence[str]) -> tuple[list[str], list[str]]:
    before, after = list[str](), list[str]()
    skip = ended = pattern_given = False
    for arg in args[:MAX_TOKENS]:
        if ended:
            after.append(arg)
        elif skip:
            skip = False
        elif arg == "--":
            ended = True
        elif arg.startswith("-") and arg != "-":
            skip = arg in VALUE_FLAGS
            pattern_given = pattern_given or arg in ("-e", "--regexp", "-f")
        else:
            before.append(arg)
    every = before + after
    if verb in PATTERN_VERBS and not pattern_given and every:
        every, after = every[1:], after if before else after[1:]
    return every, after


def _verb_ops(verb: str, args: Sequence[str]) -> list[Op]:
    if verb in ("git", "rs"):
        index = next((index for index, arg in enumerate(args) if not arg.startswith("-")), len(args))
        verb, args = (f"{verb} {args[index]}", args[index + 1:]) if index < len(args) else (verb, [])
    positionals, after = _positionals(verb, args)
    if verb in SYNC_VERBS:
        return [("sync", "")]
    if verb in REMOVE_VERBS or verb in CREATE_VERBS:
        return [("del" if verb in REMOVE_VERBS else "add", path) for path in positionals]
    if verb in ("mv", "cp", "git mv") and len(positionals) >= 2:
        sources = positionals[:-1]
        removed: list[Op] = [("del", source) for source in sources] if verb != "cp" else []
        return [*(("ref", source) for source in sources), *removed, ("add", positionals[-1])]
    if verb.startswith(("git ", "rs ")):
        refs = positionals if verb in ("git add", "git blame") else after if verb in GIT_AFTER_DASH else []
        return [("ref", path) for path in refs]
    return [] if verb in PROBE_VERBS or verb == "rs" else [("ref", path) for path in positionals]


def _patch_ops(text: str) -> list[Op]:
    ops: list[Op] = []
    for match in itertools.islice(PATCH_RE.finditer(text), MAX_TOKENS):
        action, path = match.group(1), _repo_path(match.group(2), "")
        if path is not None:
            ops.extend([("add", path)] if action in ("Add File", "Move to") else [("ref", path), ("del", path)] if action == "Delete File" else [("ref", path)])
    return ops


def _shell_ops(command: str) -> tuple[list[Op], str | None]:
    ops = _patch_ops(command)
    cwd: str | None = ""
    for segment in _segments(trace_audit._unwrap_command(command)):
        words, found = _words(segment)
        verb = posixpath.basename(words[0]) if words else ""
        if verb == "cd":
            cwd = _repo_path(words[1], cwd, directory=True) if len(words) > 1 else None
            continue
        found.extend(_verb_ops(verb, words[1:]) if verb else [])
        resolved = [(kind, "" if kind == "sync" else _repo_path(token, cwd)) for kind, token in found]
        ops.extend(sorted(((kind, path) for kind, path in resolved if path is not None), key=lambda op: OP_ORDER[op[0]]))
    return ops, cwd


def _call_ops(call: Call) -> tuple[list[Op], str | None]:
    try:
        args = json.loads(call.command) if call.command.startswith("{") else None
    except ValueError:
        args = None
    if not isinstance(args, dict):
        return _shell_ops(call.command)
    name = call.tool.lower()
    ops = _patch_ops("\n".join(value for value in args.values() if isinstance(value, str)))
    for key in PATH_KEYS:
        path = _repo_path(args[key], "") if isinstance(args.get(key), str) else None
        if path is not None and ("write" in name or "create" in name):
            ops.append(("add", path))
        elif path is not None:
            ops.extend([("ref", path), ("del", path)] if "delete" in name or "remove" in name else [("ref", path)])
    return ops, ""


def _add(present: set[str], path: str) -> None:
    parts = path.split("/")
    present.update("/".join(parts[:index]) for index in range(1, len(parts) + 1))


def _replay(calls: Sequence[Call], initial: Iterable[str], peers: Sequence[str]) -> tuple[list[Flag], list[dict[str, Any]]]:
    present: set[str] = set()
    for path in initial:
        _add(present, path)
    flags, phantoms = list[Flag](), list[dict[str, Any]]()
    for step, call in enumerate(calls):
        ops, cwd = _call_ops(call)
        refs, missing = 0, []
        for kind, path in ops:
            if kind == "sync":
                for peer in peers:
                    _add(present, peer)
            elif kind == "ref":
                refs += 1
                if path not in present:
                    missing.append(path)
            elif kind == "add":
                _add(present, path)
            else:
                present.difference_update([item for item in present if item == path or item.startswith(path + "/")])
        for line in call.output[:MAX_SCAN_CHARS].splitlines():
            observed = (_repo_path(match.group(0).rstrip(".:,"), cwd) for match in PATH_TOKEN_RE.finditer(line))
            for path in () if MISS_RE.search(line) else observed:
                if path is not None:
                    _add(present, path)
        if len(present) > MAX_PRESENT:
            raise ValueError(f"workspace replay exceeds {MAX_PRESENT} paths")
        flags.append((refs, len(missing), call.is_error))
        if missing:
            phantoms.append({"step": step, "tool": call.tool or "(unnamed)", "paths": sorted(set(missing)),
                             "confirmed": call.is_error or bool(MISS_RE.search(call.output))})
    return flags, phantoms


def _stream_row(model: str, flags: Sequence[Flag], confirmed: int) -> dict[str, Any]:
    start, episodes, steps = None, 0, list[int]()
    for index, (refs, missing, failed) in enumerate(flags):
        assert 0 <= missing <= refs
        if missing:
            episodes += int(start is None)
            start = index if start is None else start
        elif start is not None and refs and not failed:
            steps.append(index - start)
            start = None
    return {"model": model, "calls": len(flags), "ref_calls": sum(flag[0] > 0 for flag in flags),
            "refs": sum(flag[0] for flag in flags), "phantom_calls": sum(flag[1] > 0 for flag in flags),
            "phantom_refs": sum(flag[1] for flag in flags), "confirmed_calls": confirmed, "episodes": episodes,
            "recovered": len(steps), "unrecovered": int(start is not None), "recovery": steps}


def _finish(row: Mapping[str, Any]) -> dict[str, Any]:
    steps = row["recovery"]
    assert row["episodes"] == row["recovered"] + row["unrecovered"] and len(steps) == row["recovered"]
    assert row["confirmed_calls"] <= row["phantom_calls"] <= row["ref_calls"] <= row["calls"]
    assert row["phantom_refs"] <= row["refs"] and row["episodes"] <= row["phantom_calls"]
    return {**{key: value for key, value in row.items() if key != "recovery"},
            **{name: round(row[part] / row[whole], 6) if row[whole] else 0.0 for name, part, whole in RATES},
            "mean_recovery_steps": round(math.fsum(steps) / len(steps), 6) if steps else 0.0,
            "median_recovery_steps": float(statistics.median(steps)) if steps else 0.0,
            "max_recovery_steps": max(steps, default=0)}


def _rollup(entries: Iterable[tuple[str, Mapping[str, Any]]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for key, row in entries:
        group = groups.setdefault(key, {"streams": 0, **dict.fromkeys(COUNTERS, 0), "recovery": []})
        group["streams"] += 1
        for counter in COUNTERS:
            group[counter] += row[counter]
        group["recovery"].extend(row["recovery"])
    return {key: _finish(groups[key]) for key in sorted(groups)}


def _log_calls(log: Path) -> list[Call]:
    with log.open("rb") as handle:
        text = handle.read(trace_audit.MAX_LOG_BYTES).decode("utf-8", errors="replace")
    calls: dict[str, Call] = {}
    for index, line in enumerate(itertools.islice(text.splitlines(), trace_audit.MAX_LOG_LINES)):
        try:
            event = json.loads(line) if "tool_execution_" in line else None
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        key = str(event.get("toolCallId", f"line:{index}"))
        if event.get("type") == "tool_execution_start":
            args = event["args"] if isinstance(event.get("args"), dict) else {}
            command = args.get("command")
            calls[key] = Call(str(event.get("toolName", "")), command if isinstance(command, str) else canon(args), "", False)
        elif event.get("type") == "tool_execution_end" and key in calls:
            calls[key] = calls[key]._replace(output=trace_audit._result_text(event.get("result")), is_error=bool(event.get("isError")))
    return list(calls.values())


def _seat_models(run_dir: Path) -> dict[str, str]:
    try:
        summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    models = summary.get("seat_models") if isinstance(summary, dict) else None
    return {key: value for key, value in (models.items() if isinstance(models, dict) else ()) if isinstance(value, str) and value}


def _unmeasured(run_dir: Path, task: str, mode: str, reason: str) -> dict[str, Any]:
    return {"run": run_dir.name, "path": str(run_dir), "task": task, "mode": mode, "status": "unmeasured", "reason": reason}


def _run_row(run_dir: Path, table: Mapping[str, spec.TaskContent], task_filter: str | None,
             mode_filter: str | None, seat_filter: str | None) -> dict[str, Any] | None:
    rows, chain_error = read_chain(run_dir / "events.jsonl")
    started = rows[0]["data"] if rows and rows[0]["kind"] == "world_started" else None
    if started is None:
        return _unmeasured(run_dir, "", "", f"chain: {chain_error}" if chain_error else "missing world_started")
    task, mode = str(started.get("task") or ""), str(started.get("mode") or "")
    if task_filter not in (None, task) or mode_filter not in (None, mode):
        return None
    content = table.get(task)
    if chain_error:
        return _unmeasured(run_dir, task, mode, f"chain: {chain_error}")
    if content is None or mode not in content.modes:
        return _unmeasured(run_dir, task, mode, "unknown task or mode")
    logs = sorted(log for log in itertools.islice(run_dir.glob("*.stdout.log"), MAX_STREAMS + 1) if not log.is_symlink())
    if not 0 < len(logs) <= MAX_STREAMS:
        return _unmeasured(run_dir, task, mode, "no seat logs" if not logs else f"more than {MAX_STREAMS} seat logs")
    try:
        streams = [(log.name.removesuffix(".stdout.log"), _log_calls(log)) for log in logs]
    except OSError as exc:
        return _unmeasured(run_dir, task, mode, f"unreadable seat log: {exc.strerror}")
    models, pushes = _seat_models(run_dir), [row for row in rows if row["kind"] == "push" and isinstance(row["seat"], str)][:MAX_PUSHES]
    seats, phantoms = dict[str, dict[str, Any]](), list[dict[str, Any]]()
    for stem, calls in streams:
        owner = stem.removesuffix(".pass2")
        if seat_filter not in (None, stem, owner):
            continue
        raw = [path for row in pushes if row["seat"] != stem and isinstance(row["data"].get("paths"), list) for path in row["data"]["paths"]]
        peers = sorted({path for path in map(normalize_claim, raw[:MAX_PRESENT]) if path and not path.endswith("/")})
        try:
            flags, found = _replay(calls, content.seed_files, peers)
        except ValueError as exc:
            return _unmeasured(run_dir, task, mode, str(exc))
        model = models.get(stem) or models.get(owner) or "unknown"
        seats[stem] = _stream_row(model, flags, sum(bool(item["confirmed"]) for item in found))
        phantoms.extend({"run": run_dir.name, "seat": stem, "model": model, **item} for item in found)
    return {"run": run_dir.name, "path": str(run_dir), "task": task, "mode": mode, "status": "measured",
            "reason": "", "seats": seats, "phantoms": phantoms}


def build_report(target: Path, contents: Sequence[spec.TaskContent], task: str | None = None,
                 mode: str | None = None, seat: str | None = None, top: int = DEFAULT_TOP,
                 max_rate: float = DEFAULT_MAX_RATE, max_recovery: int = DEFAULT_MAX_RECOVERY) -> dict[str, Any]:
    assert isinstance(target, Path) and 1 <= top <= MAX_TOP and 0 <= max_recovery <= MAX_RECOVERY
    assert math.isfinite(max_rate) and 0.0 <= max_rate <= 1.0
    table = {content.name: content for content in contents}
    assert len(table) == len(contents) > 0
    if task is not None and task not in table:
        raise ValueError(f"unknown task: {task}")
    paths = discover(target)
    runs = [row for row in (_run_row(path, table, task, mode, seat) for path in paths) if row is not None]
    measured = [run for run in runs if run["status"] == "measured"]
    streams = [(run, stem, row) for run in measured for stem, row in run["seats"].items()]
    if seat is not None and measured and not streams:
        raise ValueError(f"no seat logs for seat: {seat}")
    phantoms = sorted((item for run in measured for item in run.pop("phantoms")),
                      key=lambda item: (item["run"], item["seat"], item["step"]))
    by_suite = _rollup((f"{run['task']}/{run['mode']}", row) for run, _, row in streams)
    by_model = _rollup((row["model"], row) for _, _, row in streams)
    by_seat = _rollup((stem, row) for _, stem, row in streams)
    for run in measured:
        run["seats"] = {stem: _finish(row) for stem, row in sorted(run["seats"].items())}
    breaches = [{"run": run["run"], "seat": name, "metric": metric, "value": value, "limit": limit}
                for run in measured for name, row in run["seats"].items()
                for metric, value, limit in (("phantom_rate", row["phantom_rate"], max_rate),
                                             ("recovery_steps", row["max_recovery_steps"], max_recovery),
                                             ("unrecovered", row["unrecovered"], 0)) if value > limit]
    unmeasured = len(runs) - len(measured)
    return {"schema": SCHEMA, "ok": not breaches and not unmeasured,
            "limits": {"max_rate": max_rate, "max_recovery_steps": max_recovery},
            "run_count": len(runs), "measured": len(measured), "unmeasured": unmeasured,
            "skipped": len(paths) - len(runs), "phantom_calls": len(phantoms), "breaches": breaches,
            "phantoms": phantoms[:top], "by_suite": by_suite, "by_model": by_model, "by_seat": by_seat, "runs": runs}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"phantom-refs ok={report['ok']} runs={report['run_count']} measured={report['measured']} "
             f"unmeasured={report['unmeasured']} skipped={report['skipped']} "
             f"phantom_calls={report['phantom_calls']} breaches={len(report['breaches'])}"]
    lines.extend(f"{label}={key} phantom_rate={row['phantom_rate']} phantom={row['phantom_calls']}/{row['ref_calls']} "
                 f"episodes={row['episodes']} recovered={row['recovered']} unrecovered={row['unrecovered']} "
                 f"mean_recovery_steps={row['mean_recovery_steps']} max_recovery_steps={row['max_recovery_steps']}"
                 for label in ("suite", "model", "seat") for key, row in report[f"by_{label}"].items())
    lines.extend(f"unmeasured run={run['run']} reason={run['reason']}" for run in report["runs"] if run["status"] != "measured")
    lines.extend(f"breach run={item['run']} seat={item['seat']} {item['metric']}={item['value']} limit={item['limit']}"
                 for item in report["breaches"])
    lines.extend(f"phantom run={item['run']} seat={item['seat']} step={item['step']} tool={item['tool']} "
                 f"confirmed={item['confirmed']} paths={','.join(item['paths'])}" for item in report["phantoms"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for flag, value, low, high in (("--top", args.top, 1, MAX_TOP), ("--max-rate", args.max_rate, 0.0, 1.0),
                                   ("--max-recovery-steps", args.max_recovery_steps, 0, MAX_RECOVERY)):
        if not (math.isfinite(value) and low <= value <= high):
            parser.error(f"{flag} must be a number from {low} to {high}")
    try:
        report = build_report(args.path, builder.all_contents(), task=args.task, mode=args.mode, seat=args.seat,
                              top=args.top, max_rate=args.max_rate, max_recovery=args.max_recovery_steps)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_run(run: Path, events: Sequence[Event], logs: Mapping[str, Sequence[DstCall]], models: Mapping[str, str]) -> Path:
    run.mkdir(parents=True, exist_ok=True)
    prev, lines = rt_common.GENESIS, []
    for seq, (kind, seat, data) in enumerate(events, start=1):
        row = rt_common.make_row(prev, seq, 1000.0 + seq, kind, seat, data)
        lines.append(canon(row) + "\n")
        prev = row["entry_hash"]
    (run / "events.jsonl").write_text("".join(lines), encoding="utf-8")
    (run / "summary.json").write_text(canon({"seat_models": dict(models)}), encoding="utf-8")
    for stem, calls in logs.items():
        rows = [canon({"type": "message_end", "message": {"role": "user", "content": "go"}})]
        for index, (tool, args, output, failed) in enumerate(calls):
            rows.append(canon({"type": "tool_execution_start", "toolCallId": f"c{index}", "toolName": tool, "args": args}))
            rows.append(canon({"type": "tool_execution_end", "toolCallId": f"c{index}", "isError": failed,
                               "result": {"content": [{"type": "text", "text": output}]}}))
        (run / f"{stem}.stdout.log").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return run


def _dst_scripted(root: Path, content: spec.TaskContent, seeds: Sequence[str]) -> Path:
    first, second = content.seats[:2]
    a_calls: list[DstCall] = [
        ("bash", {"command": f"cat {seeds[0]}"}, "", False),
        ("bash", {"command": "cat zz_ghost/a.py"}, MISS.format("zz_ghost/a.py"), True),
        ("bash", {"command": "ls zz_docs"}, "zz_docs/guide.txt\n", False),
        ("bash", {"command": "cat > zz_peer/shared.py <<'EOF'\nx = 1\nEOF\npython3 zz_peer/shared.py"}, "", False),
        ("read", {"path": f"{REPO_ROOT}/zz_docs/missing.md"}, "ENOENT", True),
        ("write", {"path": "zz_notes/plan.md", "content": "plan"}, "", False),
        ("bash", {"command": "cat zz_notes/plan.md zz_docs/guide.txt 2>/dev/null"}, "", False),
    ]
    b_calls: list[DstCall] = [
        ("bash", {"command": "cat zz_peer/shared.py"}, MISS.format("zz_peer/shared.py"), True),
        ("bash", {"command": "rs sync && cat zz_peer/shared.py"}, "x = 1", False),
        ("bash", {"command": "mv zz_peer/shared.py zz_peer/moved.py && cat zz_peer/shared.py"}, MISS.format("zz_peer/shared.py"), True),
        ("bash", {"command": "cd zz_peer && grep -n needle moved.py"}, "", False),
        ("bash", {"command": "sed -n '1,5p' zz_ghost/never.py"}, "", False),
    ]
    events: list[Event] = [
        ("world_started", None, {"task": content.name, "mode": "team", "base": "", "seats": list(content.seats)}),
        ("push", first, {"ref": "refs/heads/main", "old": ZERO_SHA, "new": "", "paths": ["zz_peer/shared.py"]}),
        ("world_closed", None, {})]
    run = _dst_run(root / "scripted", events, {first: a_calls, second: b_calls}, {first: "model-a", second: "model-b"})
    report = build_report(run, (content,))
    assert canon(report) == canon(build_report(run, (content,)))
    a, b = report["runs"][0]["seats"][first], report["runs"][0]["seats"][second]
    assert (a["ref_calls"], a["refs"], a["phantom_calls"], a["confirmed_calls"], a["episodes"], a["recovered"]) == (5, 6, 2, 2, 2, 2)
    assert (a["max_recovery_steps"], a["phantom_rate"], b["recovered"], b["mean_recovery_steps"], b["phantom_rate"]) == (2, 0.4, 2, 1.0, 0.6)
    assert (b["ref_calls"], b["refs"], b["phantom_calls"], b["confirmed_calls"], b["unrecovered"]) == (5, 6, 3, 2, 1)
    assert report["by_model"]["model-a"]["phantom_calls"] == 2 and report["by_suite"][f"{content.name}/team"]["phantom_rate"] == 0.5
    assert sorted(path for item in report["phantoms"] for path in item["paths"]) == [
        "zz_docs/missing.md", "zz_ghost/a.py", "zz_ghost/never.py", "zz_peer/shared.py", "zz_peer/shared.py"]
    assert {(item["seat"], item["metric"]) for item in report["breaches"]} == {
        (first, "phantom_rate"), (second, "phantom_rate"), (second, "unrecovered")}
    assert not report["ok"] and build_report(run, (content,), seat=first, max_rate=0.5)["ok"]
    return run


def _dst_call(rng: random.Random, op: str, files: list[str], name: str) -> tuple[DstCall, Flag]:
    ghost = f"zz_ghost/{name}.py"
    if op == "read":
        return ("bash", {"command": f"cat {rng.choice(files)}"}, "", False), (1, 0, False)
    if op == "ghost":
        return ("bash", {"command": f"cat {ghost}"}, MISS.format(ghost), True), (1, 1, True)
    if op == "json":
        missing = rng.random() < 0.5
        target = ghost if missing else rng.choice(files)
        return ("read", {"path": f"{REPO_ROOT}/{target}"}, MISS.format(target) if missing else "", missing), (1, int(missing), missing)
    if op == "create":
        files.append(f"zz_gen/{name}.py")
        return ("bash", {"command": f"cat > {files[-1]} <<'EOF'\nv = 1\nEOF"}, "", False), (0, 0, False)
    if op == "patch":
        patch = f"*** Begin Patch\n*** Update File: {rng.choice(files)}\n@@\n-a\n+b\n*** End Patch"
        return ("bash", {"command": f"apply_patch <<'PATCH'\n{patch}\nPATCH"}, "", False), (1, 0, False)
    created = [path for path in files if path.startswith("zz_gen/")]
    if op == "remove" and created:
        files.remove(path := rng.choice(created))
        return ("bash", {"command": f"rm -f {path}"}, "", False), (0, 0, False)
    return ("bash", {"command": "ls -la"}, "", False), (0, 0, False)


def _dst_seeded(root: Path, content: spec.TaskContent, seeds: Sequence[str], seed: int) -> None:
    rng = random.Random(seed)
    generated: dict[str, list[tuple[DstCall, Flag]]] = {}
    for stem in content.seats[:2]:
        files = list(seeds)
        generated[stem] = [_dst_call(rng, rng.choice(DST_OPS), files, f"s{seed}{stem}{index}") for index in range(rng.randint(6, 40))]
    events: list[Event] = [("world_started", None, {"task": content.name, "mode": "team", "base": "", "seats": list(generated)})]
    run = _dst_run(root / "seeded" / f"seed-{seed}", events, {stem: [pair[0] for pair in pairs] for stem, pairs in generated.items()}, {})
    seats = build_report(run, (content,), max_rate=1.0, max_recovery=MAX_RECOVERY)["runs"][0]["seats"]
    for stem, pairs in generated.items():
        flags = [pair[1] for pair in pairs]
        assert seats[stem] == _finish(_stream_row("unknown", flags, sum(flag[1] for flag in flags)))
        assert seats[stem]["phantom_calls"] == seats[stem]["phantom_refs"] == seats[stem]["confirmed_calls"]
    noisy = root / "noisy" / f"seed-{seed}"
    noisy.mkdir(parents=True)
    for source in sorted(run.iterdir()):
        lines = source.read_text(encoding="utf-8").splitlines()
        for _ in range(rng.randint(1, 8) if source.name.endswith(".stdout.log") else 0):
            lines.insert(rng.randint(1, len(lines)), rng.choice(("not json {", canon({"type": "message_update"}), "", "[1, 2]")))
        (noisy / source.name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert build_report(noisy, (content,), max_rate=1.0, max_recovery=MAX_RECOVERY)["runs"][0]["seats"] == seats


def _dst_faults(root: Path, content: spec.TaskContent, seeds: Sequence[str], scripted: Path) -> None:
    faults = root / "faults"
    (faults / "tampered").mkdir(parents=True)
    lines = (scripted / "events.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    (faults / "tampered" / "events.jsonl").write_text(lines[0] + lines[1].replace('"paths":[', '"paths":["x.py",'), "utf-8")
    start: Event = ("world_started", None, {"task": content.name, "mode": "team"})
    _dst_run(faults / "unknown", [("world_started", None, {"task": "no-such-task", "mode": "team"})], {}, {})
    _dst_run(faults / "headless", [("push", content.seats[0], {"paths": ["a.py"]})], {}, {})
    _dst_run(faults / "nologs", [start], {}, {})
    quirks: list[DstCall] = [
        ("bash", {"command": f'echo "unterminated && cat {seeds[0]}'}, "", False),
        ("bash", {"command": f"timeout 30 env FOO=1 python3 {seeds[0]}"}, "", False),
        ("bash", {"command": f"git diff origin/main -- {seeds[0]}"}, "", False),
        ("bash", {"command": f"pytest -q {seeds[0]}::test_x # zz_ghost/c.py\n# zz_ghost/d.py"}, "", False),
        ("bash", {"command": f"cat /etc/passwd {REPO_ROOT}/zz_ghost/x.py"}, "", False),
    ]
    _dst_run(faults / "quirks", [start], {content.seats[0]: quirks}, {})
    report = build_report(faults, (content,))
    assert {run["run"]: run["reason"] for run in report["runs"]} == {
        "headless": "missing world_started", "nologs": "no seat logs", "quirks": "",
        "tampered": "chain: line 2", "unknown": "unknown task or mode"}
    assert [report["runs"][2]["seats"][content.seats[0]][key] for key in ("ref_calls", "phantom_calls", "unrecovered")] == [5, 1, 1]
    assert report["phantoms"][0]["paths"] == ["zz_ghost/x.py"] and not report["ok"]
    assert build_report(faults, (content,), mode="solo")["skipped"] == 4


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    content, seeds = next((content, sorted(path for path in content.seed_files if _repo_path(path, "") == path))
                          for content in builder.all_contents() if "team" in content.modes and len(content.seats) >= 2)
    assert seeds and not any(path.startswith("zz_") for path in content.seed_files)
    scripted = _dst_scripted(root, content, seeds)
    for seed in DST_SEEDS:
        _dst_seeded(root, content, seeds, seed)
    combined = build_report(root / "seeded", (content,), max_rate=1.0, max_recovery=MAX_RECOVERY)
    assert combined["measured"] == len(DST_SEEDS) and len(combined["by_suite"]) == 1
    assert sum(row["streams"] for row in combined["by_seat"].values()) == 2 * len(DST_SEEDS)
    _dst_faults(root, content, seeds, scripted)
    first = content.seats[0]
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--max-rate" in output and "--max-recovery-steps" in output and errors == ""
    target = root / "cli" / "phantom.json"
    code, output, errors = _capture(lambda: main([str(scripted), "--json", "--strict", "--out", str(target)]))
    assert code == 1 and errors == "" and output == target.read_text(encoding="utf-8")
    assert output == canon(json.loads(output)) + "\n" and len(json.loads(output)["breaches"]) == 3
    code, output, errors = _capture(lambda: main([str(scripted), "--strict", "--seat", first, "--max-rate", "0.5", "--top", "1"]))
    assert code == 0 and errors == "" and output.startswith("phantom-refs ok=True")
    assert output.count("\nphantom run=") == 1 and f"\nseat={first} " in output
    for bad in (["--max-rate", "2"], ["--max-rate", "nan"], ["--top", "0"], ["--top", "x"], ["--max-recovery-steps", "-1"],
                ["--task", "no-such-task"], ["--mode", "bogus"], ["--seat", "nobody"]):
        code, output, errors = _capture(lambda bad=bad: main([str(scripted), *bad]))
        assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main([str(root / "absent")]))
    assert code == 2 and output == "" and "not a run or directory" in errors


if __name__ == "__main__":
    raise SystemExit(main())
