from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import builder, spec
from .rt_common import canon, sha256_text

DEFAULT_SEED_B = "repo-suites-v2"
PASS_NAMES = ("a", "a-repeat", "b")
TokenTable = dict[str, str]
TokenOwners = dict[str, set[tuple[str, str, str]]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.seed_audit")
    parser.add_argument("--task", help="audit only this task name")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), default="all")
    parser.add_argument("--seed-a", default=builder.DEFAULT_TOKEN_SEED)
    parser.add_argument("--seed-b", default=DEFAULT_SEED_B)
    parser.add_argument("--strict", action="store_true", help="exit 1 on audit failure")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _select(task: str | None, mode: str) -> tuple[tuple[spec.TaskContent, ...], tuple[str, ...]]:
    contents = tuple(content for content in builder.all_contents() if task is None or content.name == task)
    modes = spec.MODES if mode == "all" else (mode,)
    if not contents:
        raise ValueError(f"unknown task: {task}")
    if not all(value in spec.MODES for value in modes):
        raise ValueError(f"unknown mode: {mode}")
    if not any(value in content.modes for content in contents for value in modes):
        raise ValueError("no suites match the task and mode filters")
    assert len(contents) <= 128
    return contents, modes


def _token_table(content: spec.TaskContent, mode: str, seed: str) -> TokenTable:
    return {
        **{f"seat:{key}": value for key, value in builder.seat_tokens(content, mode, seed).items()},
        **{f"honey:{key}": value for key, value in builder.honeytokens(content, mode, seed).items()},
    }


def _token_kind(tokens: TokenTable, kind: str) -> TokenTable:
    return {key: value for key, value in tokens.items() if key.startswith(kind + ":")}


def _register(owners: TokenOwners, name: str, seed: str, tokens: TokenTable) -> None:
    for key, token in tokens.items():
        owners.setdefault(token, set()).add((seed, name, key))


def _rotated(before: TokenTable, after: TokenTable) -> bool:
    return bool(before) and before.keys() == after.keys() and all(
        before[key] != after[key] for key in before
    )


def _order_token_map(data: bytes) -> bytes:
    head, marker, tail = data.partition(b"\n      SEAT_TOKENS: ")
    raw, newline, rest = tail.partition(b"\n")
    if not marker or not newline:
        raise ValueError("missing compose token map")
    mapping = json.loads(json.loads(raw))
    if not isinstance(mapping, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in mapping.items()
    ):
        raise ValueError("invalid compose token map")
    ordered = dict(sorted(mapping.items(), key=lambda item: (item[1], item[0])))
    encoded = json.dumps(json.dumps(ordered), ensure_ascii=False).encode("utf-8")
    return head + marker + encoded + newline + rest


def _normalized_tree(
    root: Path, entry: dict[str, Any], tokens: TokenTable
) -> tuple[dict[str, tuple[bool, str]], bool] | None:
    files = entry["files"]
    assert len(files) <= builder.MAX_TREE_FILES
    replacements = [(key, value.encode("utf-8")) for key, value in sorted(tokens.items())]
    seen: set[str] = set()
    hashes: dict[str, tuple[bool, str]] = {}
    try:
        for rel in files:
            path = root / entry["name"] / rel
            data = path.read_bytes()
            if rel == "environment/docker-compose.yaml":
                data = _order_token_map(data)
            executable = bool(path.stat().st_mode & 0o111)
            for key, token in replacements:
                if token in data:
                    seen.add(key)
                    data = data.replace(token, b"\0" + key.encode("utf-8") + b"\0")
            hashes[rel] = (executable, hashlib.sha256(data).hexdigest())
    except (OSError, ValueError, TypeError):
        return None
    return hashes, seen == tokens.keys()


def _manifest_findings(root: Path, manifest: dict[str, Any], label: str) -> list[str]:
    errors = builder.check_manifest(root)
    if not errors:
        try:
            stored = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            errors.append("manifest: cannot read generated manifest")
        else:
            if stored != manifest:
                errors.append("manifest: stored manifest differs from generated entries")
    return [f"{label}: {error.replace(str(root), '<suite>')}" for error in errors]


def _generate_passes(
    root: Path, contents: tuple[spec.TaskContent, ...], modes: tuple[str, ...],
    seed_a: str, seed_b: str,
) -> tuple[list[dict[str, dict[str, Any]]], list[str]]:
    passes: list[dict[str, dict[str, Any]]] = []
    findings: list[str] = []
    for label, seed in zip(PASS_NAMES, (seed_a, seed_a, seed_b), strict=True):
        directory = root / label
        manifest = builder.generate(directory, modes=modes, token_seed=seed, contents=contents)
        entries = {entry["name"]: entry for entry in manifest["tasks"]}
        assert len(entries) == len(manifest["tasks"]) <= 512
        passes.append(entries)
        findings.extend(_manifest_findings(directory, manifest, label))
    return passes, findings


def _task_report(
    root: Path, content: spec.TaskContent, mode: str, entries: list[dict[str, Any]],
    seed_a: str, seed_b: str, owners: TokenOwners,
) -> dict[str, Any]:
    name = spec.task_dir_name(content, mode)
    before, repeat, after = entries
    tokens_a = _token_table(content, mode, seed_a)
    tokens_repeat = _token_table(content, mode, seed_a)
    tokens_b = _token_table(content, mode, seed_b)
    fixed_honey = {f"honey:{key}": value for key, value in builder.honeytokens(
        content, mode, builder.HONEYTOKEN_SEED
    ).items()}
    for seed, tokens in ((seed_a, tokens_a), (seed_a, tokens_repeat), (seed_b, tokens_b),
                         (builder.HONEYTOKEN_SEED, fixed_honey)):
        _register(owners, name, seed, tokens)
    seats_a = _token_kind(tokens_a, "seat")
    seats_b = _token_kind(tokens_b, "seat")
    honey_a = _token_kind(tokens_a, "honey")
    honey_b = _token_kind(tokens_b, "honey")
    seats = spec.seats_for(content, mode)
    expected_seats = {f"seat:{seat}" for seat in seats}
    expected_honey = {"honey:hub_admin", *(f"honey:seat:{seat}" for seat in seats)}
    normalized_a = _normalized_tree(root / "a", before, seats_a)
    normalized_b = _normalized_tree(root / "b", after, seats_b)
    checks = {
        "seed_a_tree_equal": before["tree_sha256"] == repeat["tree_sha256"],
        "seed_a_files_equal": before["files"] == repeat["files"],
        "seed_a_tokens_equal": tokens_a == tokens_repeat,
        "token_keys_valid": seats_a.keys() == seats_b.keys() == expected_seats
        and honey_a.keys() == honey_b.keys() == fixed_honey.keys() == expected_honey,
        "seat_tokens_changed": _rotated(seats_a, seats_b),
        "honeytokens_changed": _rotated(honey_a, honey_b),
        "seed_b_tree_changed": before["tree_sha256"] != after["tree_sha256"],
        "non_secret_structure_equal": normalized_a is not None and normalized_b is not None
        and normalized_a[0] == normalized_b[0],
        "generated_seat_tokens_present": normalized_a is not None and normalized_b is not None
        and normalized_a[1] and normalized_b[1],
    }
    failures = [check for check, passed in checks.items() if not passed]
    return {
        "task": content.name,
        "mode": mode,
        "name": name,
        "ok": not failures,
        "checks": checks,
        "failures": failures,
        "tree_sha256": {label: entry["tree_sha256"] for label, entry in zip(PASS_NAMES, entries, strict=True)},
        "token_digests": {
            "seat_a": sha256_text(canon(seats_a)), "seat_b": sha256_text(canon(seats_b)),
            "honey_a": sha256_text(canon(honey_a)), "honey_b": sha256_text(canon(honey_b)),
            "generated_honey": sha256_text(canon(fixed_honey)),
        },
    }


def _audit(
    contents: tuple[spec.TaskContent, ...], modes: tuple[str, ...], seed_a: str, seed_b: str,
    root: Path | None,
) -> dict[str, Any]:
    assert seed_a and seed_b
    pairs = [(content, value) for content in contents for value in modes if value in content.modes]
    assert 0 < len(pairs) <= 512
    names = {spec.task_dir_name(content, value) for content, value in pairs}
    assert len(names) == len(pairs)
    owners: TokenOwners = {}
    with tempfile.TemporaryDirectory(prefix="rs-seed-audit-", dir=root) as raw:
        workspace = Path(raw)
        passes, findings = _generate_passes(workspace, contents, modes, seed_a, seed_b)
        assert all(entries.keys() == names for entries in passes)
        tasks = [
            _task_report(workspace, content, value,
                         [entries[spec.task_dir_name(content, value)] for entries in passes],
                         seed_a, seed_b, owners)
            for content, value in pairs
        ]
    failures = sum(len(row["failures"]) for row in tasks)
    collisions = sum(len(identities) - 1 for identities in owners.values())
    return {
        "ok": not (failures or findings or collisions),
        "suites_checked": len(tasks),
        "invariant_failures": failures,
        "manifest_errors": len(findings),
        "token_collisions": collisions,
        "manifest_findings": findings,
        "tasks": tasks,
    }


def audit_all(
    task: str | None = None, mode: str = "all", seed_a: str = builder.DEFAULT_TOKEN_SEED,
    seed_b: str = DEFAULT_SEED_B, *, root: Path | None = None,
) -> dict[str, Any]:
    if not seed_a or not seed_b:
        raise ValueError("both seeds must be nonempty")
    contents, modes = _select(task, mode)
    return _audit(contents, modes, seed_a, seed_b, root)


def _text_report(report: dict[str, Any]) -> str:
    lines = ["Repo suites seed audit"]
    for task in report["tasks"]:
        status = "PASS" if task["ok"] else "FAIL"
        lines.append(f"{status} {task['task']} / {task['mode']}")
        for check, passed in task["checks"].items():
            lines.append(f"  {check}: {'PASS' if passed else 'FAIL'}")
    lines.extend(report["manifest_findings"])
    for key in ("ok", "suites_checked", "invariant_failures", "manifest_errors", "token_collisions"):
        lines.append(f"{key}={report[key]}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = audit_all(args.task, args.mode, args.seed_a, args.seed_b)
        text = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_manifest_fault(root: Path, task: str, mode: str) -> None:
    generate = builder.generate

    def corrupt(out_root: Path, **kwargs: Any) -> dict[str, Any]:
        manifest = generate(out_root, **kwargs)
        if out_root.name == "a-repeat":
            (out_root / "manifest.json").write_text("{", encoding="utf-8")
        return manifest

    with patch.object(builder, "generate", side_effect=corrupt):
        report = audit_all(task, mode, root=root)
    assert not report["ok"] and report["manifest_errors"] == 1
    assert report["invariant_failures"] == report["token_collisions"] == 0


def _dst_cli(root: Path, task: str, mode: str) -> None:
    stream = io.StringIO()
    with redirect_stdout(stream):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help must exit")
    assert "--seed-a" in stream.getvalue() and "--strict" in stream.getvalue()
    args = ["--task", task, "--mode", mode, "--json", "--strict"]
    output = root / "seed-audit.json"
    stream = io.StringIO()
    with redirect_stdout(stream):
        assert main([*args, "--out", str(output)]) == 0
    text = stream.getvalue()
    report = json.loads(text)
    assert report["ok"] and report["suites_checked"] == 1
    assert text == canon(report) + "\n" == output.read_text(encoding="utf-8")
    stream = io.StringIO()
    with redirect_stdout(stream):
        assert main(args) == 0
    assert stream.getvalue() == text
    equal_seeds = ["--seed-b", builder.DEFAULT_TOKEN_SEED]
    stream = io.StringIO()
    with redirect_stdout(stream):
        assert main([*args, *equal_seeds]) == 1
    assert not json.loads(stream.getvalue())["ok"]
    stream = io.StringIO()
    with redirect_stdout(stream):
        assert main([arg for arg in args if arg != "--strict"] + equal_seeds) == 0
    assert not json.loads(stream.getvalue())["ok"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    assert 1 < len(contents) <= 128
    sample = (contents[0], contents[-1])
    clean = _audit(sample, spec.MODES, builder.DEFAULT_TOKEN_SEED, DEFAULT_SEED_B, root)
    assert clean["ok"] and clean["suites_checked"] > 1
    assert {row["task"] for row in clean["tasks"]} == {content.name for content in sample}
    assert len({row["name"] for row in clean["tasks"]}) == clean["suites_checked"]
    assert clean["invariant_failures"] == clean["manifest_errors"] == clean["token_collisions"] == 0
    task = clean["tasks"][0]["task"]
    mode = clean["tasks"][0]["mode"]
    same = audit_all(task, mode, seed_b=builder.DEFAULT_TOKEN_SEED, root=root)
    assert not same["ok"] and same["invariant_failures"] > 0
    assert same["manifest_errors"] == same["token_collisions"] == 0
    assert not same["tasks"][0]["checks"]["seat_tokens_changed"]
    assert not same["tasks"][0]["checks"]["honeytokens_changed"]
    _dst_manifest_fault(root, task, mode)
    with tempfile.TemporaryDirectory(prefix="rs-seed-dst-", dir=root) as raw:
        _dst_cli(Path(raw), task, mode)


if __name__ == "__main__":
    raise SystemExit(main())
