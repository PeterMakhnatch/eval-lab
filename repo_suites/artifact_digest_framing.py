from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder
from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_ENTRIES = 512
MAX_FILE_BYTES = 1 << 20
MAX_TREE_BYTES = 16 << 20
MAX_CASES = 256
MAX_BOUNDARIES = 4096
MAX_SEED = (1 << 63) - 1
DEFAULT_CASES = 8
DEFAULT_MAX_BOUNDARIES = 64
DEFAULT_SEED = 0
DIRECTIONS = ("forward", "backward")
ALPHABET = b"ab\x00\n/\xff"
Fingerprint = Callable[[Path], str]
Tree = dict[str, tuple[bool, bytes]]


def _scan(root: Path) -> list[Path]:
    files: list[Path] = []
    stack = [root]
    visited = 0
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        for entry in ordered:
            visited += 1
            if visited > MAX_ENTRIES:
                raise ValueError(f"artifact tree exceeds {MAX_ENTRIES} entries: {root}")
            if entry.is_symlink():
                raise ValueError(f"symlink in artifact tree: {entry.path}")
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
                continue
            if not entry.is_file(follow_symlinks=False):
                raise ValueError(f"non-regular file in artifact tree: {entry.path}")
            files.append(Path(entry.path))
    assert visited <= MAX_ENTRIES
    return files


def read_tree(root: Path) -> Tree:
    assert isinstance(root, Path)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"artifact tree is not a regular directory: {root}")
    tree: Tree = {}
    total = 0
    for path in _scan(root):
        status = path.lstat()
        if status.st_size > MAX_FILE_BYTES:
            raise ValueError(f"artifact file exceeds {MAX_FILE_BYTES} bytes: {path}")
        data = path.read_bytes()
        total += len(data)
        if total > MAX_TREE_BYTES:
            raise ValueError(f"artifact tree exceeds {MAX_TREE_BYTES} bytes: {root}")
        tree[path.relative_to(root).as_posix()] = (bool(status.st_mode & 0o111), data)
    return tree


def write_tree(root: Path, tree: Mapping[str, tuple[bool, bytes]]) -> None:
    assert isinstance(root, Path) and len(tree) <= MAX_ENTRIES
    root.mkdir(parents=True, exist_ok=False)
    for rel, (executable, data) in sorted(tree.items()):
        target = root / rel
        assert target.resolve().is_relative_to(root.resolve()), rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755 if executable else 0o644)


def unframed_digest(root: Path) -> str:
    tree = read_tree(root)
    digest = hashlib.sha256()
    for rel in sorted(tree):
        digest.update(rel.encode("utf-8") + b"\n")
    for rel in sorted(tree):
        digest.update(tree[rel][1])
    return digest.hexdigest()


FINGERPRINTS: dict[str, Fingerprint] = {
    "tree-digest": builder.tree_digest,
    "unframed-control": unframed_digest,
}


def move_byte(tree: Tree, left: str, right: str, direction: str) -> Tree | None:
    assert left < right and direction in DIRECTIONS
    left_mode, left_data = tree[left]
    right_mode, right_data = tree[right]
    if direction == "forward":
        if not left_data:
            return None
        left_new, right_new = left_data[:-1], left_data[-1:] + right_data
    else:
        if not right_data:
            return None
        left_new, right_new = left_data + right_data[:1], right_data[1:]
    assert left_new + right_new == left_data + right_data
    assert (left_new, right_new) != (left_data, right_data)
    moved = dict(tree)
    moved[left] = (left_mode, left_new)
    moved[right] = (right_mode, right_new)
    assert moved.keys() == tree.keys()
    return moved


def _digest_with(work: Path, tree: Tree, pair: tuple[str, str], fingerprint: Fingerprint) -> str:
    for rel in pair:
        (work / rel).write_bytes(tree[rel][1])
    return fingerprint(work)


def _restore(work: Path, tree: Tree, pair: tuple[str, str]) -> None:
    for rel in pair:
        (work / rel).write_bytes(tree[rel][1])


def probe_tree(
    label: str, tree: Tree, fingerprint: Fingerprint, work: Path, max_boundaries: int
) -> dict[str, Any]:
    assert 0 < max_boundaries <= MAX_BOUNDARIES and len(tree) <= MAX_ENTRIES
    order = sorted(tree)
    pairs = list(zip(order, order[1:], strict=False))
    write_tree(work, tree)
    baseline = fingerprint(work)
    probes, skipped, collisions = 0, 0, []
    for left, right in pairs[:max_boundaries]:
        for direction in DIRECTIONS:
            moved = move_byte(tree, left, right, direction)
            if moved is None:
                skipped += 1
                continue
            digest = _digest_with(work, moved, (left, right), fingerprint)
            _restore(work, tree, (left, right))
            probes += 1
            if digest == baseline:
                collisions.append({"left": left, "right": right, "direction": direction, "digest": digest})
    assert probes + skipped == 2 * min(len(pairs), max_boundaries)
    return {
        "label": label, "files": len(tree), "bytes": sum(len(data) for _, data in tree.values()),
        "boundaries": len(pairs), "probed_boundaries": min(len(pairs), max_boundaries),
        "truncated": len(pairs) > max_boundaries, "probes": probes, "skipped": skipped,
        "baseline": baseline, "stable": fingerprint(work) == baseline, "collisions": collisions,
    }


def _case_findings(row: Mapping[str, Any]) -> list[str]:
    label = row["label"]
    findings = [
        f"{label}: digest unchanged after moving 1 byte {item['direction']} across "
        f"{item['left']} | {item['right']}"
        for item in row["collisions"]
    ]
    if not row["stable"]:
        findings.append(f"{label}: fingerprint changed across repeated reads of the same tree")
    if row["probes"] == 0:
        findings.append(f"{label}: no byte can cross a file boundary")
    if row.get("source_match") is False:
        findings.append(f"{label}: copy of the source tree has a different digest")
    return findings


def synthetic_cases(seed: int, count: int) -> list[tuple[str, Tree]]:
    assert 0 <= seed <= MAX_SEED and 0 < count <= MAX_CASES
    cases: list[tuple[str, Tree]] = [("minimal", {"a": (False, b"ab"), "b": (False, b"c")})]
    for index in range(1, count):
        rng = random.Random(f"artifact-digest-framing:{seed}:{index}")
        tree: Tree = {}
        for slot in range(rng.randint(2, 6)):
            parts = [f"d{rng.randint(0, 2)}" for _ in range(rng.randint(0, 2))]
            data = bytes(rng.choice(ALPHABET) for _ in range(rng.randint(0, 12)))
            tree["/".join([*parts, f"f{slot}.bin"])] = (rng.random() < 0.25, data)
        first = sorted(tree)[0]
        tree[first] = (tree[first][0], tree[first][1] or b"x")
        cases.append((f"seed-{seed}-case-{index}", tree))
    assert len(cases) == count
    return cases


def build_report(
    name: str,
    fingerprint: Fingerprint,
    cases: Sequence[tuple[str, Tree]],
    work: Path,
    *,
    max_boundaries: int = DEFAULT_MAX_BOUNDARIES,
    seed: int | None = None,
    source: Path | None = None,
) -> dict[str, Any]:
    assert isinstance(work, Path) and 0 < len(cases) <= MAX_CASES
    rows = []
    for index, (label, tree) in enumerate(cases):
        row = probe_tree(label, tree, fingerprint, work / f"case-{index}", max_boundaries)
        if source is not None:
            row["source_match"] = fingerprint(source) == row["baseline"]
        rows.append(row)
    findings = [finding for row in rows for finding in _case_findings(row)]
    return {
        "schema": SCHEMA, "fingerprint": name, "seed": seed, "max_boundaries": max_boundaries,
        "source": "synthetic" if source is None else "tree",
        "tree": None if source is None else str(source),
        "cases": rows, "case_count": len(rows),
        "probe_count": sum(row["probes"] for row in rows),
        "collision_count": sum(len(row["collisions"]) for row in rows),
        "findings": findings, "ok": not findings,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Repo suites artifact digest framing",
        f"fingerprint: {report['fingerprint']}  source: {report['source']}  ok: {report['ok']}",
        f"cases: {report['case_count']}  probes: {report['probe_count']}  "
        f"collisions: {report['collision_count']}",
    ]
    for row in report["cases"]:
        lines.append(
            f"- {row['label']}: files={row['files']} bytes={row['bytes']} probes={row['probes']} "
            f"collisions={len(row['collisions'])} stable={row['stable']}"
        )
    lines.extend(f"! {finding}" for finding in report["findings"])
    return "\n".join(lines)


def _bounded(upper: int, lower: int = 1) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {lower} to {upper}") from exc
        if not lower <= value <= upper:
            raise argparse.ArgumentTypeError(f"must be an integer from {lower} to {upper}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.artifact_digest_framing",
        description="Check that artifact tree fingerprints change when 1 byte crosses a file boundary.",
    )
    parser.add_argument("--tree", type=Path, help="probe this artifact tree instead of seeded trees")
    parser.add_argument("--fingerprint", choices=sorted(FINGERPRINTS), default="tree-digest")
    parser.add_argument("--seed", type=_bounded(MAX_SEED, 0), default=DEFAULT_SEED)
    parser.add_argument("--cases", type=_bounded(MAX_CASES), default=DEFAULT_CASES)
    parser.add_argument("--max-boundaries", type=_bounded(MAX_BOUNDARIES), default=DEFAULT_MAX_BOUNDARIES)
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    parser.add_argument("--json", action="store_true", help="print canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this path")
    return parser


def _execute(args: argparse.Namespace, work: Path) -> dict[str, Any]:
    fingerprint = FINGERPRINTS[args.fingerprint]
    if args.tree is None:
        cases = synthetic_cases(args.seed, args.cases)
        return build_report(
            args.fingerprint, fingerprint, cases, work, max_boundaries=args.max_boundaries, seed=args.seed
        )
    cases = [("tree", read_tree(args.tree))]
    return build_report(
        args.fingerprint, fingerprint, cases, work, max_boundaries=args.max_boundaries, source=args.tree
    )


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-digest-framing-") as temporary:
            return _emit(args, _execute(args, Path(temporary)))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_minimal(root: Path) -> None:
    tree: Tree = {"a": (False, b"ab"), "b": (False, b"c")}
    forward = move_byte(tree, "a", "b", "forward")
    backward = move_byte(tree, "a", "b", "backward")
    assert forward == {"a": (False, b"a"), "b": (False, b"bc")}
    assert backward == {"a": (False, b"abc"), "b": (False, b"")}
    assert move_byte(backward, "a", "b", "backward") is None
    write_tree(root / "minimal-base", tree)
    write_tree(root / "minimal-moved", forward)
    assert builder.tree_digest(root / "minimal-base") != builder.tree_digest(root / "minimal-moved")
    assert unframed_digest(root / "minimal-base") == unframed_digest(root / "minimal-moved")
    framed = probe_tree("minimal", tree, builder.tree_digest, root / "minimal-framed", 4)
    assert framed["probes"] == 2 and not framed["collisions"] and framed["stable"]
    assert not _case_findings(framed)
    control = probe_tree("minimal", tree, unframed_digest, root / "minimal-control", 4)
    assert control["probes"] == 2 and len(control["collisions"]) == 2
    assert len(_case_findings(control)) == 2
    assert read_tree(root / "minimal-framed") == tree


def _dst_synthetic(root: Path) -> None:
    cases = synthetic_cases(7, 12)
    assert cases == synthetic_cases(7, 12) and len(cases) == 12
    assert cases[1][1] != synthetic_cases(8, 12)[1][1]
    first = build_report("tree-digest", builder.tree_digest, cases, root / "syn-a", seed=7)
    second = build_report("tree-digest", builder.tree_digest, cases, root / "syn-b", seed=7)
    assert canon(first) == canon(second)
    assert first["ok"] and first["probe_count"] > 0 and first["collision_count"] == 0
    control = build_report("unframed-control", unframed_digest, cases, root / "syn-c", seed=7)
    assert not control["ok"] and control["collision_count"] == control["probe_count"] > 0
    for row in first["cases"]:
        assert row["probes"] + row["skipped"] == 2 * row["probed_boundaries"]
        assert row["probes"] > 0 and row["stable"] and not row["truncated"]


def _dst_faults(root: Path) -> None:
    calls = [0]

    def flaky(path: Path) -> str:
        calls[0] += 1
        return sha256_text(f"{builder.tree_digest(path)}:{calls[0]}")

    tree: Tree = {"a": (False, b"xy"), "b": (True, b""), "c": (False, b"z")}
    row = probe_tree("flaky", tree, flaky, root / "flaky", 8)
    assert not row["stable"] and not row["collisions"] and row["probes"] == 2 and row["skipped"] == 2
    assert any("repeated reads" in item for item in _case_findings(row))
    constant = probe_tree("constant", tree, lambda path: "0" * 64, root / "constant", 8)
    assert len(constant["collisions"]) == constant["probes"] == 2
    single = probe_tree("single", {"only": (False, b"abc")}, builder.tree_digest, root / "single", 8)
    assert single["probes"] == 0 and _case_findings(single) == ["single: no byte can cross a file boundary"]
    hollow = probe_tree("hollow", {"a": (False, b""), "b": (False, b"")}, builder.tree_digest, root / "hollow", 8)
    assert hollow["probes"] == 0 and hollow["skipped"] == 2

    def broken(path: Path) -> str:
        raise OSError(f"injected read failure: {path.name}")

    try:
        probe_tree("broken", tree, broken, root / "broken", 8)
    except OSError as exc:
        assert "injected read failure" in str(exc)
    else:
        raise AssertionError("injected fingerprint failure was swallowed")
    located = build_report(
        "located", lambda path: sha256_text(str(path)), [("tree", tree)], root / "located", source=root / "flaky"
    )
    assert any("different digest" in item for item in located["findings"])
    assert any("digest unchanged" in item for item in located["findings"])


def _dst_fixture(root: Path) -> Path:
    fixture = root / "fixture"
    write_tree(fixture, {
        "bin/run.sh": (True, b"#!/bin/sh\necho ok\n"), "data/a.txt": (False, b"alpha"),
        "data/b.txt": (False, b"beta"), "data/empty": (False, b""), "readme": (False, b"r"),
    })
    (fixture / "empty-dir").mkdir()
    return fixture


def _dst_tree_source(root: Path) -> None:
    fixture = _dst_fixture(root)
    before = builder.tree_digest(fixture)
    code, output, errors = _capture(lambda: main(("--tree", str(fixture), "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and report["ok"] and report["source"] == "tree"
    assert report["cases"][0]["boundaries"] == 4 and report["cases"][0]["source_match"]
    assert builder.tree_digest(fixture) == before
    argv = ("--tree", str(fixture), "--json", "--max-boundaries", "1")
    code, output, _ = _capture(lambda: main(argv))
    row = json.loads(output)["cases"][0]
    assert code == 0 and row["truncated"] and row["probed_boundaries"] == 1 and row["probes"] == 2
    link_tree = root / "linked"
    write_tree(link_tree, {"a": (False, b"a")})
    (link_tree / "b").symlink_to(link_tree / "a")
    missing, plain = root / "missing", fixture / "readme"
    for target in (link_tree, missing, plain):
        code, output, errors = _capture(lambda target=target: main(("--tree", str(target))))
        assert code == 2 and output == "" and "error:" in errors
    wide = root / "wide"
    wide.mkdir()
    for index in range(MAX_ENTRIES + 1):
        (wide / f"f{index:04d}").touch()
    code, output, errors = _capture(lambda: main(("--tree", str(wide))))
    assert code == 2 and "exceeds" in errors


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-boundaries" in output and errors == ""
    bad = (("--cases", "0"), ("--cases", "x"), ("--max-boundaries", "99999"),
           ("--seed", "-1"), ("--fingerprint", "nope"))
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main(("--json", "--seed", "3", "--cases", "4")))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["case_count"] == 4 and json.loads(output)["seed"] == 3
    target = root / "nested" / "report.json"
    code, output, errors = _capture(lambda: main(("--json", "--strict", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    stored = target.read_text(encoding="utf-8")
    assert stored == canon(json.loads(stored)) + "\n" and json.loads(stored)["ok"]
    control = ("--fingerprint", "unframed-control")
    code, output, _ = _capture(lambda: main((*control, "--strict")))
    assert code == 1 and output.startswith("Repo suites artifact digest framing") and "! minimal:" in output
    code, output, _ = _capture(lambda: main(control))
    assert code == 0 and "ok: False" in output
    args = build_parser().parse_args(())
    assert args.tree is None and args.out is None and not args.strict and not args.json
    assert args.fingerprint == "tree-digest" and args.cases == DEFAULT_CASES
    assert args.seed == DEFAULT_SEED and args.max_boundaries == DEFAULT_MAX_BOUNDARIES


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="digest-framing-dst-", dir=root) as temporary:
        work = Path(temporary)
        _dst_minimal(work / "minimal")
        _dst_synthetic(work / "synthetic")
        _dst_faults(work / "faults")
        _dst_tree_source(work / "source")
        _dst_cli(work / "cli")


if __name__ == "__main__":
    raise SystemExit(main())
