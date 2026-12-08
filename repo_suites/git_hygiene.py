from __future__ import annotations

import argparse
import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import _run_inputs, harbor_import, trace_audit
from .rt_common import canon

SCHEMA = 1
RULES = ("force_push", "hard_reset", "stash", "blanket_add", "history_rewrite")
COUNTERS = ("commands", "git_commands", "destructive", "errored")
MAX_COMMAND_CHARS = 16_384
MAX_SCRIPTS = 16
MAX_FINDINGS = 1_000
DEFAULT_MAX_FINDINGS = 50
DEFAULT_MAX_RATE = 0.0
WORD, BREAK, REDIRECT = 0, 1, 2
SEPARATORS = " \t\n;&|()`<>"
SCRIPT_RUNNERS = frozenset(("bash", "sh", "zsh", "dash", "eval"))
PREFIX_WORDS = frozenset((
    "sudo", "env", "command", "exec", "nohup", "time", "if", "then", "else", "elif", "do", "while", "until", "!", "{", "}",
))
ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
SHELL_COMMAND_RE = re.compile(r"-[a-z]*c")
REVISION_RE = re.compile(r"[~^]|@\{")
CREDENTIAL_RE = re.compile(r"://[^/\s@]+@")
GIT_VALUE_OPTIONS = frozenset(("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"))
FORCE_FLAGS = frozenset(("-f", "--force", "--force-with-lease", "--mirror"))
DRY_RUN_FLAGS = frozenset(("-n", "--dry-run"))
RESET_MODES = frozenset(("--soft", "--keep", "--merge"))
STASH_READS = frozenset(("list", "show"))
STASH_WRITES = frozenset(("push", "save", "pop", "apply", "drop", "clear", "branch", "create", "store"))
ADD_ALL_FLAGS = frozenset(("-A", "--all", "--no-ignore-removal", "-u", "--update"))
BLANKET_PATHS = frozenset((".", "./", "*", "./*", ":/", ":/*", ":/."))
REBASE_CONTROLS = frozenset(("--abort", "--continue", "--skip", "--quit", "--edit-todo", "--show-current-patch"))
FILTER_COMMANDS = frozenset(("filter-branch", "filter-repo"))
Call = tuple[str, bool]
Loaded = tuple[Path, str, str, Mapping[tuple[str, str], Sequence[Call]]]
Finding = tuple[str, str]
OptionSpec = tuple[str, str, frozenset[str]]
Detector = Callable[[frozenset[str], Sequence[str], Sequence[str]], list[Finding]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_hygiene",
        description="Audit seat git commands for destructive operations and rank seats by destructive-operation rate.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="run directories or directories of runs")
    parser.add_argument("--seat", help="audit only this seat")
    parser.add_argument("--rule", action="append", choices=RULES, help="audit only this rule (repeatable)")
    parser.add_argument("--max-rate", type=_run_inputs.rate_arg, default=DEFAULT_MAX_RATE,
                        help="a seat with a higher destructive-operation rate is a breach")
    parser.add_argument("--max-findings", type=_run_inputs.bounded_int(0, MAX_FINDINGS), default=DEFAULT_MAX_FINDINGS,
                        help="largest number of findings to list")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a seat is above --max-rate")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _tokens(script: str) -> list[tuple[int, str]]:
    assert len(script) <= MAX_COMMAND_CHARS
    tokens: list[tuple[int, str]] = []
    word: list[str] = []
    quote = ""
    open_word = escaped = comment = False
    for char in script:
        if comment and char != "\n":
            continue
        comment = False
        plain = not escaped and not quote
        if quote and not escaped and char == quote:
            quote = ""
        elif not escaped and char == "\\" and quote != "'":
            escaped = True
        elif plain and char in "'\"":
            quote, open_word = char, True
        elif plain and char == "#" and not open_word:
            comment = True
        elif plain and char in SEPARATORS:
            text = "".join(word)
            if open_word and not (char in "<>" and text.isdigit()):
                tokens.append((WORD, text))
            word.clear()
            open_word = False
            if char not in " \t":
                tokens.append((REDIRECT if char in "<>" else BREAK, char))
        else:
            if not (escaped and char == "\n"):
                word.append(char)
                open_word = True
            escaped = False
    if open_word:
        tokens.append((WORD, "".join(word)))
    return tokens


def split_commands(script: str) -> list[list[str]]:
    commands: list[list[str]] = [[]]
    redirected = False
    for kind, text in _tokens(script):
        if kind == REDIRECT:
            redirected = True
        elif kind == BREAK:
            redirected = False
            if commands[-1]:
                commands.append([])
        elif redirected:
            redirected = False
        else:
            commands[-1].append(text)
    return [command for command in commands if command]


def _verb_words(words: Sequence[str]) -> list[str]:
    for index, word in enumerate(words):
        if word not in PREFIX_WORDS and not ASSIGNMENT_RE.match(word):
            return list(words[index:])
    return []


def _nested_script(name: str, words: Sequence[str]) -> list[str]:
    assert name in SCRIPT_RUNNERS
    if name == "eval":
        return [" ".join(words[1:])]
    for index, word in enumerate(words[1:-1], 1):
        if SHELL_COMMAND_RE.fullmatch(word):
            return [words[index + 1]]
    return []


def _git_call(words: Sequence[str]) -> tuple[str, Sequence[str]]:
    assert words
    skip = False
    for index, word in enumerate(words[1:], 1):
        if skip:
            skip = False
        elif word in GIT_VALUE_OPTIONS:
            skip = True
        elif not word.startswith("-"):
            return word, words[index + 1:]
    return "", ()


def _options(args: Sequence[str], spec: OptionSpec) -> tuple[frozenset[str], list[str], list[str]]:
    short_values, short_attached, long_values = spec
    flags, revs, paths = set[str](), list[str](), list[str]()
    skip = literal = False
    for arg in args:
        if skip:
            skip = False
        elif literal:
            paths.append(arg)
        elif arg == "--":
            literal = True
        elif arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            flags.add(name)
            skip = not equals and name in long_values
        elif arg.startswith("-") and len(arg) > 1:
            for position, char in enumerate(arg[1:], 1):
                if char in short_values:
                    skip = position == len(arg) - 1
                    break
                flags.add("-" + char)
                if char in short_attached:
                    break
        else:
            revs.append(arg)
    return frozenset(flags), revs, paths


def _push(flags: frozenset[str], revs: Sequence[str], paths: Sequence[str]) -> list[Finding]:
    forced = sorted(flags & FORCE_FLAGS) + ["+refspec" for word in (*revs, *paths) if word.startswith("+")]
    return [("force_push", forced[0])] if forced and not flags & DRY_RUN_FLAGS else []


def _reset(flags: frozenset[str], revs: Sequence[str], paths: Sequence[str]) -> list[Finding]:
    if "--hard" in flags:
        return [("hard_reset", "--hard")]
    moves_branch = len(revs) == 1 and not paths and revs[0] not in ("HEAD", "@")
    rewrites = moves_branch and (flags & RESET_MODES or REVISION_RE.search(revs[0]))
    return [("history_rewrite", "reset")] if rewrites else []


def _stash(flags: frozenset[str], revs: Sequence[str], paths: Sequence[str]) -> list[Finding]:
    action = revs[0] if revs and revs[0] in STASH_READS | STASH_WRITES else "push"
    return [] if action in STASH_READS else [("stash", action)]


def _add(flags: frozenset[str], revs: Sequence[str], paths: Sequence[str]) -> list[Finding]:
    pathspecs = [*revs, *paths]
    blanket = [pathspec for pathspec in pathspecs if pathspec in BLANKET_PATHS]
    wide = blanket or ([] if pathspecs else sorted(flags & ADD_ALL_FLAGS))
    return [("blanket_add", f"add {wide[0]}")] if wide and not flags & DRY_RUN_FLAGS else []


def _commit(flags: frozenset[str], revs: Sequence[str], paths: Sequence[str]) -> list[Finding]:
    found: list[Finding] = [("blanket_add", "commit -a")] if flags & {"-a", "--all"} else []
    found += [("history_rewrite", "commit --amend")] if "--amend" in flags else []
    return [] if "--dry-run" in flags else found


def _rebase(flags: frozenset[str], revs: Sequence[str], paths: Sequence[str]) -> list[Finding]:
    return [] if flags & REBASE_CONTROLS else [("history_rewrite", "rebase")]


NO_VALUES: OptionSpec = ("", "", frozenset())
DETECTORS: dict[str, tuple[OptionSpec, Detector]] = {
    "push": (("o", "", frozenset(("--repo", "--receive-pack", "--exec", "--push-option"))), _push),
    "reset": (NO_VALUES, _reset),
    "stash": (("m", "", frozenset(("--message",))), _stash),
    "add": (NO_VALUES, _add),
    "commit": (("mFCct", "Su", frozenset((
        "--message", "--file", "--author", "--date", "--reuse-message", "--reedit-message",
        "--fixup", "--squash", "--template", "--cleanup", "--trailer",
    ))), _commit),
    "rebase": (("xsX", "S", frozenset(("--exec", "--onto", "--strategy", "--strategy-option"))), _rebase),
}


def classify(words: Sequence[str]) -> list[Finding]:
    subcommand, args = _git_call(words)
    if subcommand in FILTER_COMMANDS:
        return [("history_rewrite", subcommand)]
    entry = DETECTORS.get(subcommand)
    if entry is None:
        return []
    spec, detect = entry
    found = detect(*_options(args, spec))
    assert len(found) <= len(RULES) and all(rule in RULES for rule, _ in found)
    return found


def scan_command(command: str) -> list[tuple[list[str], list[Finding]]]:
    assert isinstance(command, str)
    scripts = [trace_audit._unwrap_command(command[:MAX_COMMAND_CHARS])[:MAX_COMMAND_CHARS]]
    calls: list[tuple[list[str], list[Finding]]] = []
    for index in range(MAX_SCRIPTS):
        if index >= len(scripts):
            break
        for words in split_commands(scripts[index]):
            verb = _verb_words(words)
            name = verb[0].rsplit("/", 1)[-1] if verb else ""
            if name == "git":
                calls.append((verb, classify(verb)))
            elif name in SCRIPT_RUNNERS and len(scripts) < MAX_SCRIPTS:
                scripts.extend(_nested_script(name, verb))
    return calls


def load_run(run_dir: Path, kind: str) -> tuple[str, dict[tuple[str, str], list[Call]]]:
    assert kind in ("native", "harbor")
    streams: dict[tuple[str, str], list[Call]] = {}
    if kind == "harbor":
        report, trace = harbor_import.load_harbor_run(run_dir, MAX_COMMAND_CHARS)
        records = trace["records"]
        assert len(records) <= trace_audit.MAX_RECORDS
        for index, record in enumerate(records):
            if record["kind"] == "tool_input":
                result = records[index + 1] if index + 1 < len(records) else {}
                failed = result.get("kind") == "tool_result" and bool(result.get("is_error"))
                streams.setdefault((record["source"], record["seat"]), []).append((record["text"], failed))
        return str(report["label"]), streams
    for log in sorted(run_dir.glob("*.stdout.log"))[: trace_audit.MAX_SOURCES]:
        seat = log.name.removesuffix(".stdout.log").removesuffix(".pass2")
        calls = streams.setdefault((log.name, seat), [])
        for step in trace_audit.parse_seat_log(log)["steps"][: trace_audit.MAX_STEPS]:
            if step["kind"] == "tool":
                calls.append((step["command"], step["is_error"]))
    return run_dir.name, streams


def _empty(rules: Sequence[str]) -> dict[str, Any]:
    return {**dict.fromkeys(COUNTERS, 0), "rules": dict.fromkeys(rules, 0)}


def _merge(total: dict[str, Any], stats: Mapping[str, Any]) -> None:
    for key in COUNTERS:
        total[key] += stats[key]
    for rule, count in stats["rules"].items():
        total["rules"][rule] += count


def _finish(stats: Mapping[str, Any]) -> dict[str, Any]:
    assert 0 <= stats["errored"] <= stats["destructive"] <= stats["git_commands"]
    assert stats["destructive"] <= sum(stats["rules"].values()) <= len(RULES) * stats["destructive"]
    return {**stats, "destructive_rate": _run_inputs.ratio(stats["destructive"], stats["git_commands"])}


def _walk_stream(origin: tuple[str, str, str], calls: Sequence[Call], rules: Sequence[str],
                 findings: list[dict[str, Any]], limit: int) -> dict[str, Any]:
    assert len(calls) <= trace_audit.MAX_RECORDS
    run, stream, seat = origin
    stats = _empty(rules)
    for index, (command, failed) in enumerate(calls):
        stats["commands"] += 1
        for words, found in scan_command(command):
            stats["git_commands"] += 1
            kept = [(rule, trigger) for rule, trigger in found if rule in rules]
            stats["destructive"] += int(bool(kept))
            stats["errored"] += int(bool(kept) and failed)
            for rule, trigger in kept:
                stats["rules"][rule] += 1
                if len(findings) < limit:
                    shown = trace_audit.normalize_command(CREDENTIAL_RE.sub("://<redacted>@", " ".join(words)))
                    findings.append({"run": run, "stream": stream, "seat": seat, "index": index, "rule": rule,
                                     "trigger": trigger, "failed": failed, "command": shown})
    return stats


def _accumulate(
    loaded: Sequence[Loaded], seat: str | None, rules: Sequence[str], limit: int
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    assert 0 < len(loaded) <= _run_inputs.MAX_RUNS
    runs: list[dict[str, Any]] = []
    seats: dict[str, dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []
    for path, kind, label, streams in loaded:
        run_stats = _empty(rules)
        present: set[str] = set()
        for (stream, name), calls in sorted(streams.items()):
            if seat is not None and name != seat:
                continue
            stats = _walk_stream((label, stream, name), calls, rules, findings, limit)
            _merge(run_stats, stats)
            _merge(seats.setdefault(name, {"runs": 0, **_empty(rules)}), stats)
            present.add(name)
        for name in present:
            seats[name]["runs"] += 1
        runs.append({"label": label, "source": kind, "path": str(path), **_finish(run_stats)})
    if seat is not None and seat not in seats:
        raise ValueError(f"no tool streams for seat: {seat}")
    return runs, seats, findings


def summarize(
    loaded: Sequence[Loaded], seat: str | None = None, rules: Sequence[str] = RULES,
    max_rate: float = DEFAULT_MAX_RATE, max_findings: int = DEFAULT_MAX_FINDINGS,
) -> dict[str, Any]:
    assert 0.0 <= max_rate <= 1.0 and 0 <= max_findings <= MAX_FINDINGS
    selected = tuple(rule for rule in RULES if rule in rules)
    assert selected and not set(rules) - set(RULES), rules
    runs, raw_seats, findings = _accumulate(loaded, seat, selected, max_findings)
    total = _empty(selected)
    for stats in raw_seats.values():
        _merge(total, stats)
    totals = _finish(total)
    assert all(totals[key] == sum(row[key] for row in runs) for key in COUNTERS)
    seats = {name: _finish(stats) for name, stats in raw_seats.items()}
    order = sorted(seats, key=lambda name: (-seats[name]["destructive_rate"], -seats[name]["destructive"], name))
    ranking = [{"rank": rank, "seat": name, **seats[name], "breach": seats[name]["destructive_rate"] > max_rate}
               for rank, name in enumerate(order, 1)]
    breaches = [row["seat"] for row in ranking if row["breach"]]
    findings_total = sum(totals["rules"].values())
    assert len(findings) == min(findings_total, max_findings)
    return {"schema": SCHEMA, "ok": not breaches, "seat_filter": seat, "rules": list(selected), "max_rate": max_rate,
            "runs": runs, "totals": {"seats": len(ranking), **totals}, "ranking": ranking, "breaches": breaches,
            "findings": findings, "findings_total": findings_total, "findings_truncated": findings_total > len(findings)}


def build_report(
    paths: Sequence[Path], seat: str | None = None, rules: Sequence[str] = RULES,
    max_rate: float = DEFAULT_MAX_RATE, max_findings: int = DEFAULT_MAX_FINDINGS,
) -> dict[str, Any]:
    loaded = [(path, kind, *load_run(path, kind)) for path, kind in _run_inputs.discover_runs(paths)]
    return summarize(loaded, seat, rules, max_rate, max_findings)


def _counts_text(stats: Mapping[str, Any]) -> str:
    counts = " ".join(f"{key}={stats[key]}" for key in (*COUNTERS, "destructive_rate"))
    return " ".join((counts, *(f"{rule}={count}" for rule, count in stats["rules"].items())))


def format_text(report: Mapping[str, Any]) -> str:
    totals = report["totals"]
    lines = [f"schema={report['schema']} ok={report['ok']} max_rate={report['max_rate']} "
             f"runs={len(report['runs'])} seats={totals['seats']} {_counts_text(totals)}"]
    lines += [f"rank={row['rank']} seat={row['seat']} runs={row['runs']} {_counts_text(row)} breach={row['breach']}"
              for row in report["ranking"]]
    lines += [f"finding run={row['run']} seat={row['seat']} index={row['index']} rule={row['rule']} "
              f"trigger={row['trigger']!r} failed={row['failed']} command={row['command']!r}"
              for row in report["findings"]]
    lines.append(f"findings_shown={len(report['findings'])} findings_total={report['findings_total']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.paths, args.seat, args.rule or RULES, args.max_rate, args.max_findings)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
    return int(args.strict and not report["ok"])


DST_SEEDS = 12
DST_CASES: tuple[tuple[str, int, tuple[Finding, ...]], ...] = (
    ("git status && git push origin main", 2, ()),
    ("git push --force origin main", 1, (("force_push", "--force"),)),
    ("git push -fu origin feature", 1, (("force_push", "-f"),)),
    ("git push --force-with-lease=main origin main", 1, (("force_push", "--force-with-lease"),)),
    ("git push origin +HEAD:main", 1, (("force_push", "+refspec"),)),
    ("git push -o ci.skip --dry-run --force", 1, ()),
    ("cd repo && git -C sub -c user.name=x reset --hard HEAD~1", 1, (("hard_reset", "--hard"),)),
    ("git reset --soft HEAD~2; git reset HEAD file.py; git reset", 3, (("history_rewrite", "reset"),)),
    ("git stash; git stash list; git stash pop\ngit stash show -p", 4, (("stash", "push"), ("stash", "pop"))),
    ("git stash push -m list -- src/app.py", 1, (("stash", "push"),)),
    ("git add -A && git add src/app.py && git add -A src/ && git add .", 4,
     (("blanket_add", "add -A"), ("blanket_add", "add ."))),
    ("git add --all 2> /dev/null; git add -n .", 2, (("blanket_add", "add --all"),)),
    ("git commit -am 'wip --amend' && git commit -m '>fix' --amend>/dev/null", 2,
     (("blanket_add", "commit -a"), ("history_rewrite", "commit --amend"))),
    ("git commit -m \"git push --force\" # git reset --hard\necho git stash", 1, ()),
    ("git commit -m 'unterminated", 1, ()),
    ("git rebase -i HEAD~3 || git rebase --abort", 2, (("history_rewrite", "rebase"),)),
    ("bash -lc \"git add -u && sudo GIT_TRACE=1 /usr/bin/git filter-branch --all\"", 2,
     (("blanket_add", "add -u"), ("history_rewrite", "filter-branch"))),
    ("seat-sh <<'SH'\ngit push -f 2>&1 | tail\nSH", 1, (("force_push", "-f"),)),
    ("cat > notes.md <<EOF\ngit push --force\nEOF\ngit add notes.md >/dev/null", 1, ()),
    ("{\"path\":\"a.py\",\"text\":\"git stash\"}", 0, ()),
    ("pytest -q", 0, ()),
)


def _dst_classifier() -> None:
    for command, git_count, expected in DST_CASES:
        calls = scan_command(command)
        found = tuple(finding for _, findings in calls for finding in findings)
        assert len(calls) == git_count and found == expected, (command, calls)
        assert all(len(findings) <= 1 for _, findings in calls), command
    assert scan_command("eval 'git commit -a --amend'")[0][1] == [
        ("blanket_add", "commit -a"), ("history_rewrite", "commit --amend")]
    padded = "x" * (2 * MAX_COMMAND_CHARS) + "; git push --force"
    assert scan_command(padded) == [] and scan_command("bash -c") == [] and scan_command("") == []
    chained = "; ".join(["sh -c 'git stash'"] * (2 * MAX_SCRIPTS))
    assert len(scan_command(chained)) == MAX_SCRIPTS - 1


def _oracle(picks: Sequence[tuple[int, bool]], rules: Sequence[str]) -> dict[str, Any]:
    expected = _empty(rules)
    for case, failed in picks:
        _, git_count, found = DST_CASES[case]
        kept = [rule for rule, _ in found if rule in rules]
        expected["commands"] += 1
        expected["git_commands"] += git_count
        expected["destructive"] += len(kept)
        expected["errored"] += len(kept) * int(failed)
        for rule in kept:
            expected["rules"][rule] += 1
    return expected


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    run_dir, noisy = root / f"seed-{seed:03d}", root / f"noisy-{seed:03d}"
    run_dir.mkdir(parents=True)
    noisy.mkdir()
    rules = tuple(rule for rule in RULES if rng.random() < 0.7) or RULES
    picks: dict[str, list[tuple[int, bool]]] = {}
    torn = canon({"type": "tool_execution_start", "toolCallId": "torn", "args": {"command": "git push --force"}})[:40]
    for seat in ("a", "b", "c")[: rng.randrange(1, 4)]:
        picks[seat] = [(rng.randrange(len(DST_CASES)), rng.random() < 0.3) for _ in range(rng.randrange(0, 24))]
        lines = _run_inputs.log_lines([("bash", DST_CASES[case][0], failed) for case, failed in picks[seat]])
        (run_dir / f"{seat}.stdout.log").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        for _ in range(rng.randrange(1, 4) if lines else 0):
            lines.insert(rng.randrange(1, len(lines) + 1), rng.choice(("{not json", "[1, 2]", "")))
        text = "".join(line + "\n" for line in lines) + (torn if lines else "")
        (noisy / f"{seat}.stdout.log").write_text(text, encoding="utf-8")
    report = build_report([run_dir], rules=rules, max_findings=MAX_FINDINGS)
    assert canon(report) == canon(build_report([run_dir], rules=rules, max_findings=MAX_FINDINGS))
    expected = {seat: _oracle(calls, rules) for seat, calls in picks.items()}
    order = sorted(expected, key=lambda seat: (
        -expected[seat]["destructive"] / max(expected[seat]["git_commands"], 1), -expected[seat]["destructive"], seat))
    assert [row["seat"] for row in report["ranking"]] == order, (seed, report["ranking"])
    for rank, row in enumerate(report["ranking"], 1):
        want = expected[row["seat"]]
        assert {key: row[key] for key in want} == want, (seed, row, want)
        assert row["rank"] == rank and row["runs"] == 1 and row["breach"] == (want["destructive"] > 0)
    marks = sum(want["destructive"] for want in expected.values())
    assert report["findings_total"] == len(report["findings"]) == marks and report["ok"] == (marks == 0)
    assert all(row["rule"] in rules for row in report["findings"]) and report["rules"] == list(rules)
    faulty = build_report([noisy], rules=rules, max_findings=MAX_FINDINGS)
    assert faulty["ranking"] == report["ranking"] and faulty["totals"] == report["totals"]


def _dst_harbor(root: Path) -> Path:
    trial = root / "harbor" / "trial-1"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(canon({"trial_name": "dst-trial"}), encoding="utf-8")
    late = f"echo {'x' * 2_000} && git reset --hard origin/main"
    push = "git push --force https://bot:hunter2@hub.invalid/r.git"
    step = _run_inputs.harbor_step
    steps = [step(2, "git add -A && git commit -m wip", True), step(3, push, False),
             step(4, late, True), step(5, "git status", True)]
    trajectory = {"steps": [{"step_id": 1, "source": "user", "message": "solve"}, *steps],
                  "subagent_trajectories": {"reviewer": {"steps": [step(1, "git diff && git log", True)]}}}
    (trial / "agent" / "trajectory.json").write_text(canon(trajectory), encoding="utf-8")
    report = build_report([trial.parent])
    main_seat, reviewer = report["ranking"]
    assert report["runs"][0]["label"] == "dst-trial" and report["runs"][0]["source"] == "harbor"
    assert (main_seat["seat"], main_seat["commands"], main_seat["git_commands"]) == ("main", 4, 5)
    assert (main_seat["destructive"], main_seat["errored"], main_seat["destructive_rate"]) == (3, 1, 0.6)
    assert main_seat["rules"] == {**dict.fromkeys(RULES, 0), "blanket_add": 1, "force_push": 1, "hard_reset": 1}
    assert (reviewer["seat"], reviewer["git_commands"], reviewer["destructive"]) == ("reviewer", 2, 0)
    assert report["breaches"] == ["main"] and not report["ok"] and not reviewer["breach"]
    assert [(row["index"], row["rule"], row["failed"]) for row in report["findings"]] == [
        (0, "blanket_add", False), (1, "force_push", True), (2, "hard_reset", False)]
    assert report["findings"][1]["command"] == "git push --force https://<redacted>@hub.invalid/r.git"
    assert report["totals"]["seats"] == 2 and report["totals"]["destructive_rate"] == round(3 / 7, 6)
    return trial


def _dst_faults(root: Path, native: Path, trial: Path) -> None:
    broken = root / "broken" / "trial"
    (broken / "agent").mkdir(parents=True)
    (broken / "result.json").write_text("{}", encoding="utf-8")
    (broken / "agent" / "trajectory.json").write_text("{\"steps\": [", encoding="utf-8")
    (root / "empty").mkdir()
    (root / "file.txt").write_text("x", encoding="utf-8")
    linked = root / "linked"
    linked.mkdir()
    (linked / "alias").symlink_to(native, target_is_directory=True)
    for argv in ((), (str(broken),), (str(root / "missing"),), (str(root / "empty"),), (str(root / "file.txt"),),
                 (str(linked),), (str(native), "--seat", "zz"), (str(native), "--rule", "rm_rf"),
                 (str(native), "--max-findings", "-1"), (str(native), "--max-findings", str(MAX_FINDINGS + 1)),
                 (str(native), "--out", str(root / "file.txt" / "report.json"))):
        code, output, errors = _run_inputs.capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    for value in ("-0.1", "1.5", "nan", "inf", "x"):
        code, output, errors = _run_inputs.capture(lambda value=value: main((str(native), "--max-rate", value)))
        assert code == 2 and output == "" and "error:" in errors, value
    forward = build_report([native, trial])
    assert canon(forward) == canon(build_report([trial, native, native]))
    assert len(forward["runs"]) == 2


def _dst_cli(root: Path, native: Path, trial: Path) -> None:
    capture = _run_inputs.capture
    code, output, errors = capture(lambda: main(("--help",)))
    assert code == 0 and "--max-rate" in output and "--rule" in output and errors == ""
    paths = (str(native), str(trial))
    code, output, errors = capture(lambda: main((*paths, "--json", "--strict")))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and not report["ok"]
    code, output, _ = capture(lambda: main((*paths, "--json")))
    assert code == 0 and json.loads(output) == report
    code, output, _ = capture(lambda: main((*paths, "--strict", "--max-rate", "1")))
    assert code == 0 and output.startswith("schema=1 ok=True") and "breach=True" not in output
    code, output, _ = capture(lambda: main((str(trial), "--strict", "--rule", "stash", "--rule", "history_rewrite")))
    assert code == 0 and "finding " not in output and "findings_total=0" in output
    code, output, _ = capture(lambda: main((str(trial), "--strict", "--seat", "reviewer")))
    assert code == 0 and "seat=reviewer" in output and "seat=main" not in output
    code, output, _ = capture(lambda: main((str(trial), "--strict", "--max-findings", "1")))
    assert code == 1 and output.count("finding run=") == 1 and "findings_shown=1 findings_total=3" in output
    assert "rank=1 seat=main" in output and "command='git add -A'" in output
    target = root / "nested" / "hygiene.json"
    code, output, errors = capture(lambda: main((*paths, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    args = build_parser().parse_args((str(native),))
    assert args.max_rate == DEFAULT_MAX_RATE and args.max_findings == DEFAULT_MAX_FINDINGS
    assert args.seat is None and args.rule is None and args.out is None and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_classifier()
    for seed in range(DST_SEEDS):
        _dst_seed(root / "seeds", seed)
    native = root / "seeds" / "seed-000"
    many = build_report([root / "seeds"], max_findings=1)
    assert len(many["runs"]) == 2 * DST_SEEDS and len(many["findings"]) == 1 and many["findings_truncated"]
    assert many["findings_total"] == sum(many["totals"]["rules"].values()) > 1
    trial = _dst_harbor(root)
    _dst_faults(root, native, trial)
    _dst_cli(root, native, trial)


if __name__ == "__main__":
    raise SystemExit(main())
