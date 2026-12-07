from __future__ import annotations

import argparse
import hashlib
import json
import random
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Any

from . import builder, spec
from .rt_common import MAX_SEED_FILES, canon, normalize_claim, run_git, seed_commit, seed_message

SCHEMA = 1
MAX_TASKS = 512
MAX_ROOT_ENTRIES = 4096
MAX_INPUT_BYTES = 64 << 20
MAX_LISTED_PATHS = 2 * MAX_SEED_FILES
DEFAULT_MAX_PATHS = 50
SIDES = (
    ("hub", "environment/hub/seed_repo.json", "environment/hub/hub_config.json"),
    ("verifier", "tests/seed_repo.json", "tests/verify_config.json"),
)
VERDICTS = ("match", "seed_files", "commit_message", "seed_files_and_commit_message", "unreconstructed")
DST_SEED = 20261207
DST_SENTINEL = "base-commit-parity-dst-text-that-no-report-may-print"
Committer = Callable[[Path, Mapping[str, str], str], str]


class _SideError(Exception):
    pass


@dataclass(frozen=True)
class _Side:
    files: dict[str, str]
    digests: dict[str, str]
    message: str


@dataclass(frozen=True)
class _Base:
    commit: str
    tree: str
    message_sha256: str
    message_bytes: int


def _path_limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a whole number of paths") from exc
    if not 0 <= value <= MAX_LISTED_PATHS:
        raise argparse.ArgumentTypeError(f"must be between 0 and {MAX_LISTED_PATHS}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.base_commit_parity",
        description="Reconstruct the hub and verifier base commits of generated tasks before "
        "launch. A mismatch is attributed to seed files, to the commit message, or to both. "
        "The report holds paths, digests and sizes, never file contents.",
    )
    parser.add_argument(
        "--root", type=Path,
        help="generated suite root or one task directory (default: a fresh temporary suite)",
    )
    parser.add_argument("--task", help="check only this task name")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), default="all")
    parser.add_argument(
        "--max-paths", type=_path_limit, default=DEFAULT_MAX_PATHS,
        help="differing seed paths listed for each task",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every base commit pair matches")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _select(
    task: str | None, mode: str
) -> tuple[tuple[spec.TaskContent, ...], tuple[str, ...], frozenset[str]]:
    contents = tuple(content for content in builder.all_contents() if task is None or content.name == task)
    modes = spec.MODES if mode == "all" else (mode,)
    if not contents:
        raise ValueError(f"unknown task: {task}")
    if not all(value in spec.MODES for value in modes):
        raise ValueError(f"unknown mode: {mode}")
    names = frozenset(
        spec.task_dir_name(content, value)
        for content in contents
        for value in modes
        if value in content.modes
    )
    if not names:
        raise ValueError("no suites match the task and mode filters")
    assert len(names) <= MAX_TASKS
    return contents, modes, names


def _is_task_dir(path: Path) -> bool:
    return (path / "task.toml").is_file() or any(
        (path / rel).exists() for _, *rels in SIDES for rel in rels
    )


def _task_dirs(root: Path, names: frozenset[str] | None) -> list[Path]:
    if not root.is_dir():
        raise ValueError(f"root is not a directory: {root}")
    if _is_task_dir(root):
        found = [root]
    else:
        entries = sorted(islice(root.iterdir(), MAX_ROOT_ENTRIES + 1))
        if len(entries) > MAX_ROOT_ENTRIES:
            raise ValueError(f"root has more than {MAX_ROOT_ENTRIES} entries: {root}")
        found = [
            path for path in entries
            if path.is_dir() and not path.is_symlink() and _is_task_dir(path)
        ]
    selected = [path for path in found if names is None or path.name in names]
    if not selected:
        reason = "match the task and mode filters" if found else "exist"
        raise ValueError(f"no generated task directories {reason} under {root}")
    if len(selected) > MAX_TASKS:
        raise ValueError(f"more than {MAX_TASKS} task directories under {root}")
    return selected


def _read_object(task_dir: Path, rel: str) -> dict[str, Any]:
    path = task_dir / rel
    if path.is_symlink() or not path.is_file():
        raise _SideError(f"missing_input:{rel}")
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise _SideError(f"unreadable_input:{rel}") from exc
    if len(data) > MAX_INPUT_BYTES:
        raise _SideError(f"oversized_input:{rel}")
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise _SideError(f"invalid_json:{rel}") from exc
    if not isinstance(value, dict):
        raise _SideError(f"invalid_json:{rel}")
    return value


def _utf8(text: Any, code: str) -> bytes:
    if not isinstance(text, str):
        raise _SideError(code)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _SideError(code) from exc


def _load_side(task_dir: Path, seed_rel: str, config_rel: str) -> _Side:
    files = _read_object(task_dir, seed_rel)
    message = _read_object(task_dir, config_rel).get("seed_message")
    if not 0 < len(files) <= MAX_SEED_FILES:
        raise _SideError(f"invalid_seed_file_count:{seed_rel}")
    digests: dict[str, str] = {}
    for rel, text in files.items():
        _utf8(rel, f"invalid_seed_path:{seed_rel}")
        if normalize_claim(rel) != rel or rel.endswith("/"):
            raise _SideError(f"invalid_seed_path:{seed_rel}")
        digests[rel] = hashlib.sha256(_utf8(text, f"invalid_seed_content:{seed_rel}")).hexdigest()
    if not _utf8(message, f"invalid_seed_message:{config_rel}"):
        raise _SideError(f"invalid_seed_message:{config_rel}")
    assert isinstance(message, str) and len(digests) == len(files)
    return _Side(files, digests, message)


class _Rebuilder:
    def __init__(self, workspace: Path, commit: Committer) -> None:
        assert workspace.is_dir()
        self.workspace = workspace
        self.commit = commit
        self.attempts = 0
        self.bases: dict[str, _Base] = {}

    def base(self, side: _Side) -> _Base:
        inputs = canon({"files": side.digests, "message": side.message})
        key = hashlib.sha256(inputs.encode("utf-8")).hexdigest()
        known = self.bases.get(key)
        if known is not None:
            return known
        self.attempts += 1
        assert self.attempts <= 2 * MAX_TASKS
        repo = self.workspace / f"seed-{self.attempts}"
        try:
            sha = self.commit(repo, side.files, side.message)
            raw = run_git(["cat-file", "commit", sha], cwd=repo).stdout
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise _SideError(f"seed_commit_failed:{type(exc).__name__}") from exc
        head, separator, stored = raw.partition(b"\n\n")
        tree = head.split(b"\n", 1)[0].decode("ascii").removeprefix("tree ")
        assert separator and len(sha) == len(tree) == 40, (sha, tree)
        base = _Base(sha, tree, hashlib.sha256(stored).hexdigest(), len(stored))
        self.bases[key] = base
        return base


def _rebuild_side(
    task_dir: Path, seed_rel: str, config_rel: str, rebuilder: _Rebuilder
) -> tuple[_Side | None, _Base | None, dict[str, Any]]:
    side: _Side | None = None
    base: _Base | None = None
    error: str | None = None
    try:
        side = _load_side(task_dir, seed_rel, config_rel)
        base = rebuilder.base(side)
    except _SideError as exc:
        error = str(exc)
    assert (base is None) == (error is not None)
    return side, base, {
        "commit": base.commit if base else None,
        "tree": base.tree if base else None,
        "message_sha256": base.message_sha256 if base else None,
        "message_bytes": base.message_bytes if base else None,
        "seed_files": len(side.files) if side else None,
        "error": error,
    }


def _path_differences(hub: Mapping[str, str], verifier: Mapping[str, str]) -> list[dict[str, Any]]:
    assert len(hub) <= MAX_SEED_FILES and len(verifier) <= MAX_SEED_FILES
    rows: list[dict[str, Any]] = []
    for rel in sorted(hub.keys() | verifier.keys()):
        left, right = hub.get(rel), verifier.get(rel)
        if left != right:
            kind = "content" if left and right else "hub_only" if left else "verifier_only"
            rows.append({"path": rel, "kind": kind, "hub_sha256": left, "verifier_sha256": right})
    return rows


def _task_report(task_dir: Path, rebuilder: _Rebuilder, max_paths: int) -> dict[str, Any]:
    (hub_side, hub, hub_row), (verifier_side, verifier, verifier_row) = (
        _rebuild_side(task_dir, seed_rel, config_rel, rebuilder) for _, seed_rel, config_rel in SIDES
    )
    row: dict[str, Any] = {
        "name": task_dir.name,
        "ok": False,
        "verdict": "unreconstructed",
        "seed_files_differ": None,
        "commit_message_differs": None,
        "hub": hub_row,
        "verifier": verifier_row,
        "path_differences_total": 0,
        "path_differences": [],
    }
    if hub is None or verifier is None or hub_side is None or verifier_side is None:
        return row
    files_differ = hub.tree != verifier.tree
    message_differs = hub.message_sha256 != verifier.message_sha256
    assert (hub.commit == verifier.commit) == (not files_differ and not message_differs)
    paths = _path_differences(hub_side.digests, verifier_side.digests) if files_differ else []
    row.update(
        ok=hub.commit == verifier.commit,
        verdict=VERDICTS[files_differ + 2 * message_differs],
        seed_files_differ=files_differ,
        commit_message_differs=message_differs,
        path_differences_total=len(paths),
        path_differences=paths[:max_paths],
    )
    return row


def check_root(
    root: Path,
    *,
    names: frozenset[str] | None = None,
    max_paths: int = DEFAULT_MAX_PATHS,
    commit: Committer = seed_commit,
    workspace: Path | None = None,
) -> dict[str, Any]:
    assert isinstance(root, Path) and 0 <= max_paths <= MAX_LISTED_PATHS
    task_dirs = _task_dirs(root.resolve(), names)
    with tempfile.TemporaryDirectory(prefix="rs-base-parity-", dir=workspace) as raw:
        rebuilder = _Rebuilder(Path(raw), commit)
        tasks = [_task_report(task_dir, rebuilder, max_paths) for task_dir in task_dirs]
    verdicts = {verdict: sum(row["verdict"] == verdict for row in tasks) for verdict in VERDICTS}
    assert sum(verdicts.values()) == len(tasks) > 0
    return {
        "schema": SCHEMA,
        "ok": verdicts["match"] == len(tasks),
        "tasks_checked": len(tasks),
        "verdicts": verdicts,
        "tasks": tasks,
    }


def check_generated(
    task: str | None = None,
    mode: str = "all",
    *,
    max_paths: int = DEFAULT_MAX_PATHS,
    commit: Committer = seed_commit,
    workspace: Path | None = None,
) -> dict[str, Any]:
    contents, modes, names = _select(task, mode)
    with tempfile.TemporaryDirectory(prefix="rs-base-parity-suite-", dir=workspace) as raw:
        suite = Path(raw) / "suite"
        builder.generate(suite, modes=modes, contents=contents)
        report = check_root(
            suite, names=names, max_paths=max_paths, commit=commit, workspace=Path(raw)
        )
    assert report["tasks_checked"] == len(names)
    return report


def _show(value: str) -> str:
    return value if value.isprintable() else ascii(value)


def _task_lines(task: Mapping[str, Any]) -> list[str]:
    hub, verifier = task["hub"], task["verifier"]
    status = {"match": "MATCH", "unreconstructed": "UNRECONSTRUCTED"}.get(
        task["verdict"], "MISMATCH"
    )
    sides = " ".join(
        f"{label}={row['commit'] or 'error:' + row['error']}"
        for label, row in (("hub", hub), ("verifier", verifier))
    )
    lines = [f"{status} {_show(task['name'])} verdict={task['verdict']} {sides}"]
    if status != "MISMATCH":
        return lines
    lines.append(
        f"  seed_files={'differ' if task['seed_files_differ'] else 'equal'} "
        f"hub_tree={hub['tree']} verifier_tree={verifier['tree']} "
        f"paths={task['path_differences_total']}"
    )
    lines.append(
        f"  commit_message={'differ' if task['commit_message_differs'] else 'equal'} "
        f"hub_sha256={hub['message_sha256']} verifier_sha256={verifier['message_sha256']}"
    )
    for item in task["path_differences"]:
        lines.append(
            f"  {item['kind']} {_show(item['path'])} "
            f"hub_sha256={item['hub_sha256'] or '-'} verifier_sha256={item['verifier_sha256'] or '-'}"
        )
    hidden = task["path_differences_total"] - len(task["path_differences"])
    if hidden:
        lines.append(f"  {hidden} more differing paths not listed")
    return lines


def _text_report(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites base commit parity"]
    for task in report["tasks"]:
        lines.extend(_task_lines(task))
    counts = " ".join(f"{verdict}={count}" for verdict, count in report["verdicts"].items())
    lines.append(f"ok={report['ok']} tasks_checked={report['tasks_checked']} {counts}")
    return "\n".join(lines) + "\n"


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if args.root is None:
        return check_generated(args.task, args.mode, max_paths=args.max_paths)
    filtered = args.task is not None or args.mode != "all"
    names = _select(args.task, args.mode)[2] if filtered else None
    return check_root(args.root, names=names, max_paths=args.max_paths)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _run(args)
        text = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_copy(source: Path, target: Path, edits: Mapping[str, Mapping[str, Any]]) -> None:
    for _, *rels in SIDES:
        for rel in rels:
            value = json.loads((source / rel).read_text(encoding="utf-8"))
            value.update(edits.get(rel, {}))
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value), encoding="utf-8")


def _dst_faults(source: Path, root: Path, path: str, message: str) -> None:
    hub_seed, hub_config = SIDES[0][1:]
    verifier_seed, verifier_config = SIDES[1][1:]
    changed = {"seed_message": f"seed: {DST_SENTINEL}"}
    variants: dict[str, dict[str, dict[str, Any]]] = {
        "content": {verifier_seed: {path: DST_SENTINEL}},
        "paths": {
            hub_seed: {"extra/hub.sh": DST_SENTINEL},
            verifier_seed: {"extra/verifier.txt": DST_SENTINEL},
        },
        "message": {verifier_config: changed},
        "both": {verifier_seed: {path: DST_SENTINEL}, verifier_config: changed},
        "whitespace": {verifier_config: {"seed_message": message + " \n\n"}},
        "bad-path": {hub_seed: {"../escape": DST_SENTINEL}},
        "bad-content": {verifier_seed: {path: 7}},
        "bad-utf8": {hub_seed: {path: "\ud800"}},
        "bad-message": {verifier_config: {"seed_message": ""}},
        "bad-json": {},
        "missing": {},
    }
    for name, edits in variants.items():
        _dst_copy(source, root / name, edits)
    (root / "bad-json" / hub_config).write_text("{", encoding="utf-8")
    (root / "missing" / verifier_seed).unlink()


def _dst_happy(content: spec.TaskContent, task_dir: Path, work: Path) -> None:
    expected = seed_commit(work / "direct", dict(content.seed_files), seed_message(content.name))
    report = check_root(task_dir, workspace=work)
    row = report["tasks"][0]
    assert report["ok"] and report["schema"] == SCHEMA and report["tasks_checked"] == 1
    assert report["verdicts"] == {verdict: int(verdict == "match") for verdict in VERDICTS}
    assert row["ok"] and row["verdict"] == "match" and row["name"] == task_dir.name
    assert row["hub"] == row["verifier"] and row["hub"]["error"] is None
    assert row["hub"]["commit"] == expected and len(row["hub"]["tree"]) == 40
    assert row["hub"]["seed_files"] == len(content.seed_files)
    assert row["seed_files_differ"] is False and row["commit_message_differs"] is False
    assert row["path_differences"] == [] and row["path_differences_total"] == 0
    assert _text_report(report).startswith("Repo suites base commit parity\nMATCH ")


def _dst_mismatches(rows: Mapping[str, Mapping[str, Any]], path: str) -> None:
    for name, files_differ, message_differs in (
        ("content", True, False), ("paths", True, False),
        ("message", False, True), ("both", True, True), ("whitespace", False, False),
    ):
        row, hub, verifier = rows[name], rows[name]["hub"], rows[name]["verifier"]
        assert row["verdict"] == VERDICTS[files_differ + 2 * message_differs], name
        assert row["seed_files_differ"] is files_differ, name
        assert row["commit_message_differs"] is message_differs, name
        assert (hub["tree"] != verifier["tree"]) == files_differ, name
        assert (hub["message_sha256"] != verifier["message_sha256"]) == message_differs, name
        assert (hub["commit"] == verifier["commit"]) == row["ok"], name
        assert bool(row["path_differences_total"]) == files_differ, name
    sentinel = hashlib.sha256(DST_SENTINEL.encode("utf-8")).hexdigest()
    listed = rows["content"]["path_differences"]
    assert len(listed) == rows["content"]["path_differences_total"] == 1
    assert listed[0]["path"] == path and listed[0]["kind"] == "content"
    assert listed[0]["verifier_sha256"] == sentinel != listed[0]["hub_sha256"]
    assert rows["paths"]["path_differences_total"] == 2
    assert rows["paths"]["path_differences"] == [
        {"path": "extra/hub.sh", "kind": "hub_only", "hub_sha256": sentinel, "verifier_sha256": None}
    ]
    assert rows["both"]["path_differences"] == listed
    assert rows["message"]["hub"]["message_bytes"] < rows["message"]["verifier"]["message_bytes"]


def _dst_fault_report(faults: Path, content: spec.TaskContent, path: str) -> None:
    argv = ("--root", str(faults), "--json", "--strict", "--max-paths", "1")
    code, output, errors = _capture(lambda: main(argv))
    assert code == 1 and errors == ""
    report = json.loads(output)
    rows = {row["name"]: row for row in report["tasks"]}
    assert not report["ok"] and report["tasks_checked"] == len(rows) == 11
    assert report["verdicts"] == {
        "match": 1, "seed_files": 2, "commit_message": 1,
        "seed_files_and_commit_message": 1, "unreconstructed": 6,
    }
    _dst_mismatches(rows, path)
    hub_seed, hub_config = SIDES[0][1:]
    verifier_seed, verifier_config = SIDES[1][1:]
    for name, failed, alive, code_text in (
        ("bad-path", "hub", "verifier", f"invalid_seed_path:{hub_seed}"),
        ("bad-content", "verifier", "hub", f"invalid_seed_content:{verifier_seed}"),
        ("bad-utf8", "hub", "verifier", f"invalid_seed_content:{hub_seed}"),
        ("bad-message", "verifier", "hub", f"invalid_seed_message:{verifier_config}"),
        ("bad-json", "hub", "verifier", f"invalid_json:{hub_config}"),
        ("missing", "verifier", "hub", f"missing_input:{verifier_seed}"),
    ):
        row = rows[name]
        assert row["verdict"] == "unreconstructed" and not row["ok"], name
        assert row["seed_files_differ"] is None and row["commit_message_differs"] is None, name
        assert row[failed]["error"] == code_text and row[failed]["commit"] is None, name
        assert row[alive]["error"] is None and len(row[alive]["commit"]) == 40, name
    text = _text_report(report)
    assert "MISMATCH content verdict=seed_files " in text
    assert "MISMATCH message verdict=commit_message " in text
    assert "  1 more differing paths not listed\n" in text
    assert f"UNRECONSTRUCTED missing verdict=unreconstructed hub={rows['missing']['hub']['commit']}" in text
    secrets = [DST_SENTINEL, *(body for body in content.seed_files.values() if len(body) >= 32)]
    assert len(secrets) > 1 and not any(secret in output or secret in text for secret in secrets)


def _dst_failing(fail_call: int) -> Committer:
    calls: list[int] = []

    def commit(repo: Path, files: Mapping[str, str], message: str) -> str:
        calls.append(len(calls) + 1)
        if calls[-1] == fail_call:
            raise RuntimeError(f"injected git failure {DST_SENTINEL}")
        return seed_commit(repo, files, message)

    return commit


def _dst_git_faults(task_dir: Path, work: Path, rng: random.Random) -> None:
    labels = [label for label, _, _ in SIDES]
    for fail_call in rng.sample((1, 2), 2):
        report = check_root(task_dir, commit=_dst_failing(fail_call), workspace=work)
        row = report["tasks"][0]
        failed, alive = labels[fail_call - 1], labels[2 - fail_call]
        assert not report["ok"] and report["verdicts"]["unreconstructed"] == 1
        assert row["verdict"] == "unreconstructed" and row["path_differences"] == []
        assert row[failed]["error"] == "seed_commit_failed:RuntimeError"
        assert row[failed]["commit"] is None and row[failed]["tree"] is None
        assert row[alive]["error"] is None and len(row[alive]["commit"]) == 40
        assert DST_SENTINEL not in canon(report) + _text_report(report)


def _dst_cli(task_dir: Path, faults: Path, work: Path) -> None:
    first, other = builder.all_contents()[:2]
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--root", "--max-paths", "--strict", "--json", "--out"))
    target = work / "nested" / "parity.json"
    passing = ("--root", str(task_dir), "--json", "--strict", "--out", str(target))
    code, output, errors = _capture(lambda: main(passing))
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    assert output == canon(json.loads(output)) + "\n" == target.read_text(encoding="utf-8")
    failing = ("--root", str(faults / "missing"))
    code, output, errors = _capture(lambda: main((*failing, "--strict")))
    assert code == 1 and errors == "" and output.startswith("Repo suites base commit parity\n")
    assert "UNRECONSTRUCTED missing " in output and output.endswith(" unreconstructed=1\n")
    code, repeated, errors = _capture(lambda: main(failing))
    assert code == 0 and errors == "" and repeated == output
    for argv in (
        ("--root", str(work / "absent")),
        ("--root", str(work / "nested")),
        ("--root", str(task_dir), "--task", other.name),
        ("--task", "not-a-real-suite"),
        ("--mode", "invalid"),
        ("--max-paths", "-1"),
        ("--max-paths", "many"),
    ):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    generated = ("--task", first.name, "--mode", first.modes[0], "--json", "--strict")
    code, output, errors = _capture(lambda: main(generated))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and report["tasks_checked"] == 1
    assert report["tasks"][0]["name"] == task_dir.name


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(DST_SEED)
    content = builder.all_contents()[0]
    mode = content.modes[0]
    path = rng.choice(sorted(content.seed_files))
    with tempfile.TemporaryDirectory(prefix="rs-base-parity-dst-", dir=root) as raw:
        work = Path(raw)
        builder.generate(work / "suite", modes=(mode,), contents=(content,))
        task_dir = work / "suite" / spec.task_dir_name(content, mode)
        faults = work / "faults"
        _dst_happy(content, task_dir, work)
        _dst_faults(task_dir, faults, path, seed_message(content.name))
        _dst_fault_report(faults, content, path)
        _dst_git_faults(faults / "message", work, rng)
        _dst_cli(task_dir, faults, work)
    args = build_parser().parse_args(())
    assert args.root is None and args.task is None and args.mode == "all" and args.out is None
    assert args.max_paths == DEFAULT_MAX_PATHS and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
