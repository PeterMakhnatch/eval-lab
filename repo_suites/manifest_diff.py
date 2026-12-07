from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NoReturn

from . import builder, spec
from .rt_common import canon

MAX_TASKS = 512
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class UsageError(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="python -m repo_suites.manifest_diff")
    parser.add_argument("--before", required=True, help="manifest.json or its containing directory")
    parser.add_argument("--after", help="manifest.json or its containing directory; generate when omitted")
    parser.add_argument("--task", help="task-family filter")
    parser.add_argument(
        "--mode", choices=(*spec.MODES, "all"), default="all",
        help="mode to generate when --after is omitted (default: all)",
    )
    parser.add_argument("--profile", choices=spec.PROFILES, default=spec.DEFAULT_PROFILE)
    parser.add_argument("--strict", action="store_true", help="exit 1 when drift is detected")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of Markdown")
    parser.add_argument("--out", help="write the report to this path instead of stdout")
    return parser


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _safe_name(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value) and value not in (".", "..")
        and "/" not in value and "\\" not in value
        and all(ord(char) >= 32 and ord(char) != 127 for char in value)
    )


def _safe_file_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _validate_entry(entry: Any, index: int, source: Path) -> None:
    label = f"{source}: task entry {index}"
    if not isinstance(entry, dict):
        raise ValueError(f"{label} must be an object")
    if not _safe_name(entry.get("name")):
        raise ValueError(f"{label} has an invalid name")
    if not isinstance(entry.get("task"), str) or not isinstance(entry.get("mode"), str):
        raise ValueError(f"{label} task and mode must be strings")
    if not _is_sha256(entry.get("tree_sha256")):
        raise ValueError(f"{label} has an invalid tree_sha256")
    files = entry.get("files")
    if not isinstance(files, dict):
        raise ValueError(f"{label} files must be an object")
    for path, digest in files.items():
        if not _safe_file_path(path):
            raise ValueError(f"{label} has an unsafe file path")
        if not _is_sha256(digest):
            raise ValueError(f"{label} has an invalid file hash for {path!r}")


def _validate_manifest(value: Any, source: Path) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{source}: manifest must be an object")
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        raise ValueError(f"{source}: schema_version must be integer 1")
    tasks = value.get("tasks")
    if not isinstance(tasks, list) or len(tasks) > MAX_TASKS:
        raise ValueError(f"{source}: tasks must be a list with at most {MAX_TASKS} entries")
    names: set[str] = set()
    for index, entry in enumerate(tasks):
        _validate_entry(entry, index, source)
        name = entry["name"]
        if name in names:
            raise ValueError(f"{source}: duplicate task entry name {name!r}")
        names.add(name)
    return value


def load_manifest(value: str | Path) -> dict[str, Any]:
    supplied = Path(value)
    source = supplied / "manifest.json" if supplied.is_dir() else supplied
    try:
        with source.open("r", encoding="utf-8") as stream:
            manifest = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read manifest {source}: {exc}") from exc
    return _validate_manifest(manifest, source)


def _changed_task(name: str, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_files, after_files = before["files"], after["files"]
    added = {path: after_files[path] for path in sorted(after_files.keys() - before_files.keys())}
    removed = {path: before_files[path] for path in sorted(before_files.keys() - after_files.keys())}
    modified = {
        path: {"before": before_files[path], "after": after_files[path]}
        for path in sorted(before_files.keys() & after_files.keys())
        if before_files[path] != after_files[path]
    }
    return {
        "name": name,
        "before_tree_sha256": before["tree_sha256"],
        "after_tree_sha256": after["tree_sha256"],
        "files": {"added": added, "removed": removed, "modified": modified},
    }


def compare_manifests(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_tasks = {entry["name"]: entry for entry in before["tasks"]}
    after_tasks = {entry["name"]: entry for entry in after["tasks"]}
    added = sorted(after_tasks.keys() - before_tasks.keys())
    removed = sorted(before_tasks.keys() - after_tasks.keys())
    changed = []
    for name in sorted(before_tasks.keys() & after_tasks.keys()):
        old, new = before_tasks[name], after_tasks[name]
        if old["tree_sha256"] != new["tree_sha256"] or old["files"] != new["files"]:
            changed.append(_changed_task(name, old, new))
    return {
        "drift_detected": bool(added or removed or changed),
        "added_tasks": added,
        "removed_tasks": removed,
        "changed_tasks": changed,
    }


def _name_section(lines: list[str], title: str, names: list[str]) -> None:
    lines.append(f"## {title}")
    lines.extend(f"- `{name}`" for name in names) if names else lines.append("- None")
    lines.append("")


def _file_section(lines: list[str], title: str, files: dict[str, Any], kind: str) -> None:
    lines.append(f"#### {title}")
    if not files:
        lines.append("- None")
    for path, value in files.items():
        if kind == "modified":
            lines.extend((f"- `{path}`", f"  - Before: `{value['before']}`", f"  - After: `{value['after']}`"))
        else:
            label = "After" if kind == "added" else "Before"
            lines.append(f"- `{path}` — {label}: `{value}`")
    lines.append("")


def format_markdown(report: dict[str, Any]) -> str:
    lines = ["# Manifest diff", ""]
    if not report["drift_detected"]:
        lines.append("No drift detected.")
        return "\n".join(lines) + "\n"
    _name_section(lines, "Added tasks", report["added_tasks"])
    _name_section(lines, "Removed tasks", report["removed_tasks"])
    lines.append("## Changed tasks")
    if not report["changed_tasks"]:
        lines.extend(("- None", ""))
    for task in report["changed_tasks"]:
        lines.extend((
            f"### `{task['name']}`",
            f"- Tree before: `{task['before_tree_sha256']}`",
            f"- Tree after: `{task['after_tree_sha256']}`",
            "",
        ))
        files = task["files"]
        _file_section(lines, "Added files", files["added"], "added")
        _file_section(lines, "Removed files", files["removed"], "removed")
        _file_section(lines, "Modified files", files["modified"], "modified")
    return "\n".join(lines).rstrip() + "\n"


def _filter_task(manifest: dict[str, Any], task: str | None) -> dict[str, Any]:
    if task is None:
        return manifest
    return {"schema_version": 1, "tasks": [entry for entry in manifest["tasks"] if entry["task"] == task]}


def _generate_after(task: str | None, mode: str, profile: str) -> dict[str, Any]:
    contents = builder.all_contents()
    if task is not None:
        contents = tuple(content for content in contents if content.name == task)
        if not contents:
            raise ValueError(f"unknown task family: {task!r}")
    modes = spec.MODES if mode == "all" else (mode,)
    with tempfile.TemporaryDirectory(prefix="manifest-diff-") as temporary:
        root = Path(temporary)
        builder.generate(
            root, modes=modes, token_seed=builder.DEFAULT_TOKEN_SEED,
            contents=contents, profile=profile,
        )
        return load_manifest(root)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        before = load_manifest(args.before)
        explicit_after = args.after is not None
        after = load_manifest(args.after) if explicit_after else _generate_after(
            args.task, args.mode, args.profile
        )
        before, after = _filter_task(before, args.task), _filter_task(after, args.task)
        if explicit_after and args.task is not None and not before["tasks"] and not after["tasks"]:
            raise ValueError(f"task family {args.task!r} has no entries in either manifest")
        report = compare_manifests(before, after)
        rendered = canon(report) + "\n" if args.json else format_markdown(report)
        if args.out:
            Path(args.out).write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
    except (ValueError, OSError, AssertionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 1 if args.strict and report["drift_detected"] else 0


def _manifest(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema_version": 1, "tasks": tasks}


def _entry(
    name: str, tree: str, files: dict[str, str], task: str = "family",
) -> dict[str, Any]:
    return {"name": name, "task": task, "mode": "team", "tree_sha256": tree, "files": files}


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canon(manifest) + "\n", encoding="utf-8")


def _dst_compare() -> dict[str, Any]:
    old_files = {"keep": "1" * 64, "modify": "2" * 64, "remove": "3" * 64}
    new_files = {"keep": "1" * 64, "modify": "4" * 64, "add": "5" * 64}
    before = _manifest([_entry("common", "0" * 64, old_files), _entry("removed", "0" * 64, {})])
    after = _manifest([_entry("common", "6" * 64, new_files), _entry("added", "0" * 64, {})])
    same = compare_manifests(before, before)
    assert same == {"drift_detected": False, "added_tasks": [], "removed_tasks": [], "changed_tasks": []}
    assert "No drift detected." in format_markdown(same)
    report = compare_manifests(before, after)
    assert report["added_tasks"] == ["added"] and report["removed_tasks"] == ["removed"]
    change = report["changed_tasks"][0]
    assert change["files"] == {
        "added": {"add": "5" * 64}, "removed": {"remove": "3" * 64},
        "modified": {"modify": {"before": "2" * 64, "after": "4" * 64}},
    }
    assert report["drift_detected"] and canon(report) == canon(compare_manifests(before, after))
    tree_only = compare_manifests(
        _manifest([_entry("tree", "0" * 64, old_files)]),
        _manifest([_entry("tree", "7" * 64, old_files)]),
    )
    empty_files = {"added": {}, "removed": {}, "modified": {}}
    assert tree_only["changed_tasks"][0]["files"] == empty_files
    rendered = format_markdown(report)
    tree_rendered = format_markdown(tree_only)
    assert all(section in rendered for section in ("## Added tasks", "## Removed tasks", "## Changed tasks"))
    assert "Before: `2" in rendered and "After: `4" in rendered
    assert tree_rendered.count("#### ") == 3 and tree_rendered.count("- None") == 5
    return report


def _dst_invalid(before_path: Path, after_path: Path) -> None:
    invalid_path = before_path.parent / "invalid.json"
    _write_manifest(invalid_path, {"schema_version": True, "tasks": []})
    cases = (
        ["--before", str(invalid_path), "--after", str(after_path)],
        ["--before", str(before_path.parent / "missing.json"), "--after", str(after_path)],
        ["--before", str(before_path), "--after", str(after_path), "--task", "absent"],
        [],
    )
    for argv in cases:
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            assert main(argv) == 2 and out.getvalue() == ""
        assert "error:" in err.getvalue()
    for name in ("a/b", "a\\b", ".", "..", ""):
        bad = _manifest([_entry(name, "0" * 64, {})])
        _write_manifest(invalid_path, bad)
        try:
            load_manifest(invalid_path)
        except ValueError:
            continue
        raise AssertionError(name)


def _dst_cli(root: Path, report: dict[str, Any]) -> None:
    before_path, after_path = root / "before.json", root / "after.json"
    old_files = {"keep": "1" * 64, "modify": "2" * 64, "remove": "3" * 64}
    new_files = {"keep": "1" * 64, "modify": "4" * 64, "add": "5" * 64}
    _write_manifest(before_path, _manifest([
        _entry("common", "0" * 64, old_files), _entry("removed", "0" * 64, {}),
    ]))
    _write_manifest(after_path, _manifest([
        _entry("common", "6" * 64, new_files), _entry("added", "0" * 64, {}),
    ]))
    base = ["--before", str(before_path), "--after", str(after_path)]
    with redirect_stdout(StringIO()) as out:
        assert main([*base, "--strict", "--json"]) == 1
    assert out.getvalue() == canon(report) + "\n"
    output_path = root / "report.json"
    with redirect_stdout(StringIO()) as out:
        assert main([*base, "--json", "--out", str(output_path)]) == 0
    assert out.getvalue() == "" and output_path.read_text(encoding="utf-8") == canon(report) + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main([*base, "--task", "family", "--json"]) == 0
    assert json.loads(out.getvalue()) == report
    one_side = root / "one-side.json"
    _write_manifest(one_side, _manifest([]))
    with redirect_stdout(StringIO()) as out:
        assert main([
            "--before", str(before_path), "--after", str(one_side), "--task", "family", "--json",
        ]) == 0
    assert json.loads(out.getvalue())["removed_tasks"] == ["common", "removed"]
    with redirect_stdout(StringIO()) as out:
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("help did not exit")
    assert "--before" in out.getvalue()
    _dst_invalid(before_path, after_path)


def _dst_generation(root: Path) -> None:
    content = builder.all_contents()[0]
    empty_path = root / "empty.json"
    _write_manifest(empty_path, _manifest([]))
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
        assert main([
            "--before", str(empty_path), "--task", content.name,
            "--mode", "team", "--strict", "--json",
        ]) == 1
    generated = json.loads(out.getvalue())
    assert generated["added_tasks"] == [content.name]
    assert generated["removed_tasks"] == generated["changed_tasks"] == []


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    report = _dst_compare()
    _dst_cli(root, report)
    _dst_generation(root)


if __name__ == "__main__":
    raise SystemExit(main())
