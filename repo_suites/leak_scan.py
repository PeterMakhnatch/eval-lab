from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder, spec
from .rt_common import canon, normalize_claim, path_owned

SCHEMA = 1
MAX_TASKS = 512
MAX_ENTRIES = 4096
MAX_FILE_BYTES = 4 << 20
MAX_TOTAL_BYTES = 64 << 20
MIN_EMBEDDED_BYTES = 32
HUB_CARRIERS = (
    "environment/hub/seed_repo.json",
    "environment/hub/assets.json",
    "environment/hub/hub_config.json",
)
PRIVATE_ARTIFACTS = {
    "answer_key": ("solution/gold.json", "solution/solve.py"),
    "hidden_test": ("tests/hidden.json", "tests/gates.py", "tests/verify_config.json"),
}
Finding = dict[str, str]
Signatures = dict[str, tuple[bytes, ...]]
MAX_SIGNATURE_VALUES = spec.MAX_FILES * 9 + 5


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.leak_scan",
        description="Scan generated seat-facing files for copies of protected task content.",
    )
    parser.add_argument("--suite-dir", type=Path, help="built suite root or task directory")
    parser.add_argument("--task", help="task family or generated directory name")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), default="all")
    parser.add_argument("--strict", action="store_true", help="exit 1 on findings")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _signatures(
    root: Path, content: spec.TaskContent, mode: str, findings: list[Finding],
) -> Signatures:
    public = {text.strip() for text in content.seed_files.values()}
    gold = [text for files in content.gold_files.values() for text in files.values()]
    rendered = builder.render_task(content, mode, builder.DEFAULT_TOKEN_SEED)
    sources = {
        "answer_key": [text for text in gold if text.strip() not in public],
        "hidden_test": list(content.hidden_files.values()),
    }
    result: Signatures = {}
    for kind, artifacts in PRIVATE_ARTIFACTS.items():
        values = sources[kind] + [rendered[path] for path in artifacts]
        built = _built_sources(root, artifacts, findings)
        if kind == "answer_key":
            built = [text for text in built if text.strip() not in public]
        values.extend(built)
        result[kind] = tuple(sorted({text.strip().encode("utf-8") for text in values if text.strip()}))
        assert len(result[kind]) <= MAX_SIGNATURE_VALUES * 2
    assert all(result.values())
    return result


def _encoded_signatures(signatures: Signatures) -> Signatures:
    result: Signatures = {}
    for kind, values in signatures.items():
        encoded = set(values)
        for value in values:
            text = value.decode("utf-8")
            for ascii_only in (True, False):
                encoded.add(json.dumps(text, ensure_ascii=ascii_only)[1:-1].encode("utf-8"))
        result[kind] = tuple(sorted(encoded))
    return result


def _finding(check: str, path: str, detail: str) -> Finding:
    assert check and path and detail
    return {"check": check, "path": path, "detail": detail}


def _matching(data: bytes, signatures: Signatures) -> set[str]:
    stripped = data.strip()
    return {
        kind for kind, values in signatures.items()
        if any(value == stripped or (len(value) >= MIN_EMBEDDED_BYTES and value in data) for value in values)
    }


def _safe_directory(root: Path, rel: str, findings: list[Finding]) -> Path | None:
    current = root
    for part in Path(rel).parts:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            findings.append(_finding("unscanned", rel, "missing or unsafe directory"))
            return None
    return current


def _walk(root: Path, rel: str, findings: list[Finding]) -> list[str]:
    directory = _safe_directory(root, rel, findings)
    if directory is None:
        return []
    files: list[str] = []
    stack = [directory]
    visited = 0
    for _ in range(MAX_ENTRIES):
        if not stack:
            return sorted(files)
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_ENTRIES:
                    raise ValueError("seat-facing tree exceeds entry limit")
                path = Path(entry.path)
                name = path.relative_to(root).as_posix()
                if entry.is_symlink():
                    findings.append(_finding("unscanned", name, "symbolic link in seat-facing tree"))
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    files.append(name)
                else:
                    findings.append(_finding("unscanned", name, "not a regular file"))
    raise ValueError("seat-facing tree exceeds directory limit")


def _read(root: Path, rel: str, remaining: int, findings: list[Finding]) -> bytes | None:
    assert remaining >= 0
    path = root / rel
    if path.is_symlink() or not path.is_file():
        findings.append(_finding("unscanned", rel, "missing or unsafe regular file"))
        return None
    limit = min(MAX_FILE_BYTES, remaining)
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        findings.append(_finding("unscanned", rel, "could not read file"))
        return None
    if len(data) > limit:
        findings.append(_finding("unscanned", rel, "scan byte limit exceeded"))
        return None
    return data


def _sealed_payloads(text: str, rel: str) -> list[str]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("invalid sealed table")
    if rel == "solution/gold.json":
        if len(value) > 8 or not all(isinstance(table, dict) for table in value.values()):
            raise ValueError("invalid answer table")
        tables = tuple(value.values())
    else:
        tables = (value,)
    result: list[str] = []
    for table in tables:
        if len(table) > spec.MAX_FILES or not all(isinstance(item, str) for item in table.values()):
            raise ValueError("invalid sealed file table")
        result.extend(table.values())
    return result


def _built_sources(root: Path, artifacts: tuple[str, ...], findings: list[Finding]) -> list[str]:
    assert 0 < len(artifacts) <= 3
    if _safe_directory(root, artifacts[0].split("/")[0], findings) is None:
        return []
    values: list[str] = []
    for rel in artifacts:
        data = _read(root, rel, MAX_FILE_BYTES, findings)
        if data is None:
            continue
        try:
            text = data.decode("utf-8")
            nested = _sealed_payloads(text, rel) if rel in ("solution/gold.json", "tests/hidden.json") else []
            for value in nested:
                value.encode("utf-8")
        except (ValueError, RecursionError):
            findings.append(_finding("unscanned", rel, "invalid sealed reference"))
            continue
        values.append(text)
        values.extend(nested)
    assert len(values) <= MAX_SIGNATURE_VALUES
    return values


def _json_carrier(data: bytes, path: str, content: spec.TaskContent,
                  signatures: Signatures, findings: list[Finding]) -> set[str]:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        findings.append(_finding("unscanned", path, "invalid JSON carrier"))
        return set()
    if path in HUB_CARRIERS and not isinstance(value, dict):
        findings.append(_finding("unscanned", path, "expected JSON object"))
        return set()
    kinds: set[str] = set()
    if path == HUB_CARRIERS[0]:
        assert isinstance(value, dict)
        if len(value) > MAX_ENTRIES:
            findings.append(_finding("unscanned", path, "seed file count exceeds limit"))
            return kinds
        for key in value:
            if normalize_claim(key) != key or key.endswith("/"):
                findings.append(_finding("unscanned", path, "invalid seed repository path"))
                break
            if path_owned(key, content.protected_prefixes):
                kinds.add("protected_path")
    stack = [value]
    for _ in range(MAX_ENTRIES * 8):
        if not stack:
            return kinds
        item = stack.pop()
        if isinstance(item, str):
            try:
                kinds.update(_matching(item.encode("utf-8"), signatures))
            except UnicodeEncodeError:
                findings.append(_finding("unscanned", path, "invalid Unicode carrier"))
                return kinds
        elif isinstance(item, dict):
            if len(stack) + len(item) * 2 > MAX_ENTRIES * 8:
                break
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            if len(stack) + len(item) > MAX_ENTRIES * 8:
                break
            stack.extend(item)
    findings.append(_finding("unscanned", path, "JSON scan entry limit exceeded"))
    return kinds


def _files(root: Path, content: spec.TaskContent, mode: str, findings: list[Finding]) -> list[str]:
    paths = _walk(root, "environment/seat", findings) + _walk(root, "instructions", findings)
    if _safe_directory(root, "environment/hub", findings) is not None:
        paths.extend(HUB_CARRIERS)
    required = {f"instructions/{seat}.md" for seat in spec.seats_for(content, mode)}
    required.add("environment/seat/Dockerfile")
    for path in sorted(required - set(paths)):
        findings.append(_finding("unscanned", path, "required seat-facing file is absent"))
    assert len(paths) <= MAX_ENTRIES * 2 + len(HUB_CARRIERS)
    return sorted(paths)


def scan_task(root: Path, content: spec.TaskContent, mode: str) -> dict[str, Any]:
    assert isinstance(root, Path) and mode in content.modes
    if root.is_symlink() or not root.is_dir():
        raise ValueError("task directory is absent or unsafe")
    findings: list[Finding] = []
    signatures = _signatures(root, content, mode, findings)
    encoded = _encoded_signatures(signatures)
    scanned = size = 0
    for path in _files(root, content, mode, findings):
        data = _read(root, path, MAX_TOTAL_BYTES - size, findings)
        if data is None:
            continue
        size += len(data)
        scanned += 1
        kinds = _matching(data, encoded)
        if path.startswith("environment/seat/") and path_owned(
            path.removeprefix("environment/seat/"), content.protected_prefixes,
        ):
            kinds.add("protected_path")
        if path in HUB_CARRIERS or path.endswith(".json"):
            kinds.update(_json_carrier(data, path, content, signatures, findings))
        for kind in sorted(kinds):
            findings.append(_finding(kind, path, "protected content or path in seat-facing input"))
    findings.sort(key=lambda row: (row["path"], row["check"], row["detail"]))
    return {"name": spec.task_dir_name(content, mode), "task": content.name, "mode": mode,
            "ok": not findings, "files_scanned": scanned, "bytes_scanned": size, "findings": findings}


def _selected(task: str | None, mode: str) -> dict[str, tuple[spec.TaskContent, str]]:
    if mode not in (*spec.MODES, "all"):
        raise ValueError("unknown mode")
    contents = builder.all_contents()
    assert 0 < len(contents) <= 128
    selected = {
        spec.task_dir_name(content, value): (content, value)
        for content in contents for value in content.modes
        if (mode == "all" or mode == value)
        and (task is None or task in (content.name, spec.task_dir_name(content, value)))
    }
    if not selected:
        raise ValueError("no tasks match the filters")
    assert len(selected) <= MAX_TASKS
    return selected


def _task_dirs(root: Path, selected: Mapping[str, tuple[spec.TaskContent, str]]) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("suite directory is absent or unsafe")
    if root.name in selected and (root / "task.toml").is_file():
        return [root]
    result: list[Path] = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_ENTRIES:
                raise ValueError("suite directory entry limit exceeded")
            if entry.name not in selected:
                continue
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                raise ValueError("unsafe selected task directory")
            result.append(Path(entry.path))
    if not result:
        raise ValueError("no built task directories match the filters")
    return sorted(result)


def scan_suite(root: Path, task: str | None = None, mode: str = "all") -> dict[str, Any]:
    selected = _selected(task, mode)
    rows = [scan_task(path, *selected[path.name]) for path in _task_dirs(root, selected)]
    total = sum(len(row["findings"]) for row in rows)
    return {"schema": SCHEMA, "ok": total == 0, "task_count": len(rows),
            "total_findings": total, "tasks": rows}


def _generated_report(task: str | None, mode: str) -> dict[str, Any]:
    selected = _selected(task, mode)
    with tempfile.TemporaryDirectory(prefix="rs-leak-scan-") as raw:
        root = Path(raw)
        for content, value in selected.values():
            builder.write_task(content, value, root, token_seed=builder.DEFAULT_TOKEN_SEED, overwrite=False)
        return scan_suite(root, task, mode)


def _text_report(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites leak scan (static seat-facing inputs)"]
    for row in report["tasks"]:
        status = "PASS" if row["ok"] else "FAIL"
        lines.append(f"{status} {row['name']} files_scanned={row['files_scanned']}")
        for finding in row["findings"]:
            lines.append(f"  {finding['check']} {finding['path']}: {finding['detail']}")
    lines.append(f"task_count={report['task_count']} total_findings={report['total_findings']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = (scan_suite(args.suite_dir, args.task, args.mode) if args.suite_dir is not None
                  else _generated_report(args.task, args.mode))
        text = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_cli(root: Path, clean: bool, task: str) -> None:
    output = StringIO()
    with redirect_stdout(output):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("help must exit")
    assert "--suite-dir" in output.getvalue()
    output = StringIO()
    target = root / "report.json"
    args = ["--suite-dir", str(root), "--task", task, "--mode", "team"]
    with redirect_stdout(output):
        assert main([*args, "--json", "--strict", "--out", str(target)]) == int(not clean)
    assert output.getvalue() == target.read_text(encoding="utf-8")
    assert json.loads(output.getvalue())["ok"] is clean
    output = StringIO()
    with redirect_stdout(output):
        assert main(args) == 0
    assert ("PASS" if clean else "FAIL") in output.getvalue()


def _dst_faults(root: Path, content: spec.TaskContent, seed: int) -> None:
    rng = random.Random(seed)
    directory = root / spec.task_dir_name(content, "team")
    seat_file = directory / "environment/seat" / f"fixture-{rng.randrange(1 << 24):06x}.txt"
    gold = rng.choice([text for files in content.gold_files.values() for text in files.values()])
    hidden = rng.choice(list(content.hidden_files.values()))
    seat_file.write_text(gold, encoding="utf-8")
    seed_path = directory / HUB_CARRIERS[0]
    original = seed_path.read_bytes()
    table = json.loads(original)
    protected = rng.choice(sorted(content.hidden_files))
    table[protected] = hidden
    seed_path.write_text(canon(table), encoding="utf-8")
    report = scan_suite(root)
    findings = {(row["path"], row["check"]) for row in report["tasks"][0]["findings"]}
    assert (seat_file.relative_to(directory).as_posix(), "answer_key") in findings
    assert (HUB_CARRIERS[0], "hidden_test") in findings
    assert (HUB_CARRIERS[0], "protected_path") in findings
    assert report == scan_suite(root)
    assert gold not in canon(report) and hidden not in canon(report)
    _dst_cli(root, False, content.name)
    seat_file.unlink()
    seed_path.write_bytes(original)
    assert scan_suite(root)["ok"]
    seat_file.symlink_to(seed_path)
    assert any(row["check"] == "unscanned" for row in scan_suite(root)["tasks"][0]["findings"])
    seat_file.unlink()
    seed_path.write_text("not JSON", encoding="utf-8")
    assert not scan_suite(root)["ok"]
    seed_path.write_bytes(original)
    assert scan_suite(root)["ok"]


def _dst_built_reference(root: Path, content: spec.TaskContent) -> None:
    directory = root / spec.task_dir_name(content, "team")
    sealed = directory / "tests/hidden.json"
    original = sealed.read_bytes()
    table = json.loads(original)
    marker = "synthetic-dst-reference-" + str(random.Random(43).getrandbits(128))
    table[next(iter(sorted(table)))] = marker
    sealed.write_text(canon(table), encoding="utf-8")
    assert scan_suite(root)["ok"]
    asset = directory / HUB_CARRIERS[1]
    asset_original = asset.read_bytes()
    assets = json.loads(asset_original)
    assets["synthetic-dst"] = marker
    asset.write_text(canon(assets), encoding="utf-8")
    report = scan_suite(root)
    assert any(row["check"] == "hidden_test" and row["path"] == HUB_CARRIERS[1]
               for row in report["tasks"][0]["findings"])
    assert marker not in canon(report)
    asset.write_bytes(asset_original)
    sealed.write_bytes(original)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from . import suite_incident

    content = suite_incident.CONTENT
    with tempfile.TemporaryDirectory(prefix="rs-leak-dst-", dir=root) as raw:
        workspace = Path(raw)
        builder.generate(workspace, contents=(content,), modes=content.modes)
        clean = scan_suite(workspace)
        assert clean["ok"] and clean["task_count"] == len(content.modes)
        assert clean == scan_suite(workspace)
        _dst_cli(workspace, True, content.name)
        for seed in (17, 29):
            _dst_faults(workspace, content, seed)
        _dst_built_reference(workspace, content)
        assert clean == scan_suite(workspace)
    args = build_parser().parse_args(())
    assert args.mode == "all" and args.suite_dir is None and args.out is None
    assert not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
