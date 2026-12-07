from __future__ import annotations

import argparse
import io
import itertools
import json
import random
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence, Set
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_SHARDS = 1024
MAX_TESTS = 1_000_000
MAX_ASSIGNMENTS = 4_000_000
MAX_INPUT_BYTES = 256 << 20
MAX_ID_CHARS = 4096
MAX_NAME_CHARS = 128
TESTS_KEY = "tests"
DST_SEEDS = 24


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ci_shard_partition",
        description=(
            "Compare CI shard assignments with the unsharded test inventory. Report each "
            "inventory test ID that no shard runs, each test ID that 2 or more shards run "
            "together with every such shard, and each assigned test ID that the inventory "
            "does not hold. A .json file holds a list of test IDs or an object with a "
            "tests list; any other file holds 1 test ID on each line."
        ),
    )
    parser.add_argument("--inventory", type=Path, required=True, help="unsharded test inventory file")
    parser.add_argument(
        "--assignments", type=Path,
        help="JSON object that maps each shard name to its list of test IDs",
    )
    parser.add_argument(
        "--shard", action="append", default=[], metavar="NAME=PATH",
        help="test ID file of 1 shard; repeat the option for each shard",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict", action="store_true",
        help="exit 1 when the shards do not partition the inventory",
    )
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _read_text(path: Path) -> str:
    assert isinstance(path, Path)
    with path.open("rb") as handle:
        data = handle.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"{path}: input exceeds {MAX_INPUT_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: input is not UTF-8") from exc


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members: dict[str, Any] = {}
    for key, value in pairs:
        if key in members:
            raise ValueError(f"JSON object repeats the member {canon(key)}")
        members[key] = value
    return members


def _load_json(path: Path) -> Any:
    text = _read_text(path)
    try:
        return json.loads(text, object_pairs_hook=_unique_members)
    except RecursionError as exc:
        raise ValueError(f"{path}: JSON nesting is too deep") from exc
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _test_ids(value: Any, source: str) -> set[str]:
    if not isinstance(value, list):
        raise ValueError(f"{source}: expected a list of test IDs")
    if len(value) > MAX_TESTS:
        raise ValueError(f"{source}: more than {MAX_TESTS} test IDs")
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item or item != item.strip() or len(item) > MAX_ID_CHARS:
            raise ValueError(f"{source}: invalid test ID {json.dumps(item)[:120]}")
        if item in seen:
            raise ValueError(f"{source}: test ID {canon(item)} is listed more than once")
        seen.add(item)
    assert len(seen) == len(value)
    return seen


def read_test_ids(path: Path) -> set[str]:
    assert isinstance(path, Path)
    if path.suffix.lower() != ".json":
        lines = _read_text(path).split("\n")
        return _test_ids([stripped for line in lines if (stripped := line.strip())], str(path))
    value = _load_json(path)
    if isinstance(value, dict):
        if TESTS_KEY not in value:
            raise ValueError(f"{path}: expected a list of test IDs or an object with a {TESTS_KEY} list")
        value = value[TESTS_KEY]
    return _test_ids(value, str(path))


def _shard_name(name: Any, source: str) -> str:
    if not isinstance(name, str) or not name or name != name.strip() or len(name) > MAX_NAME_CHARS:
        raise ValueError(f"{source}: invalid shard name {json.dumps(name)[:120]}")
    return name


def _shard_files(specs: Sequence[str]) -> dict[str, Path]:
    if len(specs) > MAX_SHARDS:
        raise ValueError(f"more than {MAX_SHARDS} shards")
    files: dict[str, Path] = {}
    for spec in specs:
        name, separator, raw = spec.partition("=")
        if not separator or not raw:
            raise ValueError(f"--shard expects NAME=PATH, got {canon(spec)}")
        if _shard_name(name, "--shard") in files:
            raise ValueError(f"--shard names the shard {canon(name)} more than once")
        files[name] = Path(raw)
    return files


def load_shards(assignments: Path | None, files: Mapping[str, Path]) -> dict[str, set[str]]:
    shards: dict[str, set[str]] = {}
    if assignments is not None:
        table = _load_json(assignments)
        if not isinstance(table, dict):
            raise ValueError(f"{assignments}: expected an object that maps shard names to test ID lists")
        if len(table) > MAX_SHARDS:
            raise ValueError(f"{assignments}: more than {MAX_SHARDS} shards")
        for name, tests in table.items():
            source = f"{assignments}: shard {canon(name)}"
            shards[_shard_name(name, str(assignments))] = _test_ids(tests, source)
    for name, path in files.items():
        if name in shards:
            raise ValueError(f"shard {canon(name)} is in {assignments} and in --shard")
        shards[name] = read_test_ids(path)
    if not 0 < len(shards) <= MAX_SHARDS:
        raise ValueError(f"expected between 1 and {MAX_SHARDS} shards, got {len(shards)}")
    return shards


def _owners(shards: Mapping[str, Set[str]]) -> tuple[dict[str, list[str]], int]:
    owners: dict[str, list[str]] = {}
    assignment_count = 0
    for name in sorted(shards):
        assignment_count += len(shards[name])
        if assignment_count > MAX_ASSIGNMENTS:
            raise ValueError(f"the shards hold more than {MAX_ASSIGNMENTS} assignments")
        for test_id in shards[name]:
            owners.setdefault(test_id, []).append(name)
    return owners, assignment_count


def _owner_rows(owners: Mapping[str, list[str]], test_ids: Iterable[str]) -> list[dict[str, Any]]:
    return [{"test_id": test_id, "shards": owners[test_id]} for test_id in sorted(test_ids)]


def _count_by_shard(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        for name in row["shards"]:
            counts[name] = counts.get(name, 0) + 1
    return counts


def build_report(inventory: Set[str], shards: Mapping[str, Set[str]]) -> dict[str, Any]:
    if not 0 < len(inventory) <= MAX_TESTS:
        raise ValueError(f"expected between 1 and {MAX_TESTS} inventory test IDs, got {len(inventory)}")
    if not 0 < len(shards) <= MAX_SHARDS:
        raise ValueError(f"expected between 1 and {MAX_SHARDS} shards, got {len(shards)}")
    owners, assignment_count = _owners(shards)
    missing = sorted(test_id for test_id in inventory if test_id not in owners)
    duplicates = _owner_rows(owners, (test_id for test_id, names in owners.items() if len(names) > 1))
    unknown = _owner_rows(owners, (test_id for test_id in owners if test_id not in inventory))
    duplicate_counts = _count_by_shard(duplicates)
    unknown_counts = _count_by_shard(unknown)
    ok = not (missing or duplicates or unknown)
    assert len(owners) - len(unknown) + len(missing) == len(inventory)
    assert assignment_count == len(owners) + sum(duplicate_counts.values()) - len(duplicates)
    assert not ok or assignment_count == len(inventory)
    return {
        "schema": SCHEMA,
        "ok": ok,
        "inventory_count": len(inventory),
        "shard_count": len(shards),
        "assignment_count": assignment_count,
        "missing_count": len(missing),
        "duplicate_count": len(duplicates),
        "unknown_count": len(unknown),
        "missing": missing,
        "duplicates": duplicates,
        "unknown": unknown,
        "shards": [
            {
                "shard": name,
                "test_count": len(shards[name]),
                "duplicate_count": duplicate_counts.get(name, 0),
                "unknown_count": unknown_counts.get(name, 0),
            }
            for name in sorted(shards)
        ],
    }


def compare_files(
    inventory: Path, assignments: Path | None, files: Mapping[str, Path]
) -> dict[str, Any]:
    report = build_report(read_test_ids(inventory), load_shards(assignments, files))
    report["inventory"] = str(inventory)
    return report


def _text_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"inventory={canon(report['inventory'])} ok={canon(report['ok'])} "
        f"inventory_count={report['inventory_count']} shard_count={report['shard_count']} "
        f"assignment_count={report['assignment_count']} missing_count={report['missing_count']} "
        f"duplicate_count={report['duplicate_count']} unknown_count={report['unknown_count']}"
    ]
    for row in report["shards"]:
        lines.append(
            f"shard={canon(row['shard'])} test_count={row['test_count']} "
            f"duplicate_count={row['duplicate_count']} unknown_count={row['unknown_count']}"
        )
    lines.extend(f"missing test_id={canon(test_id)}" for test_id in report["missing"])
    for label, key in (("duplicate", "duplicates"), ("unknown", "unknown")):
        lines.extend(
            f"{label} test_id={canon(row['test_id'])} shards={canon(row['shards'])}"
            for row in report[key]
        )
    return "\n".join(lines)


def _write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"--out must name a regular file: {path}")
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "report"
        with temporary.open("x", encoding="utf-8") as output:
            print(text, file=output)
        temporary.replace(path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        files = _shard_files(args.shard)
        inputs = [args.inventory, *files.values()]
        if args.assignments is not None:
            inputs.append(args.assignments)
        if args.out is not None and any(args.out.resolve() == path.resolve() for path in inputs):
            raise ValueError("--out must not overwrite an input file")
        report = compare_files(args.inventory, args.assignments, files)
        text = canon(report) if args.json else _text_report(report)
        if args.out is None:
            print(text)
        else:
            _write_report(args.out, text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_put(root: Path, name: str, data: bytes) -> str:
    assert name and len(data) <= 1 << 16
    path = root / name
    path.write_bytes(data)
    return str(path)


def _dst_write_ids(path: Path, test_ids: Collection[str], rng: random.Random) -> None:
    ordered = sorted(test_ids)
    rng.shuffle(ordered)
    if path.suffix == ".json":
        value: Any = ordered if rng.random() < 0.5 else {TESTS_KEY: ordered, "collector": "pytest"}
        path.write_text(json.dumps(value), encoding="utf-8")
        return
    newline = rng.choice(("\n", "\r\n", " \n\n"))
    path.write_bytes("".join(f"{test_id}{newline}" for test_id in ordered).encode("utf-8"))


def _dst_case(rng: random.Random) -> tuple[set[str], dict[str, set[str]], dict[str, Any]]:
    names = [f"shard-{index}" for index in range(rng.randint(1, 6))]
    clean = rng.random() < 0.3
    inventory = {
        f"tests/test_m{index % 5}.py::test_case[é {index}]" for index in range(rng.randint(1, 40))
    }
    stale = {
        f"tests/test_gone.py::test_old[{index}]" for index in range(0 if clean else rng.randint(0, 3))
    }
    shards: dict[str, set[str]] = {name: set() for name in names}
    owners: dict[str, list[str]] = {}
    for test_id in sorted(inventory | stale):
        wanted = 1 if clean else rng.choice((int(test_id in stale), 1, 1, 1, 1, 1, 2, 3))
        owners[test_id] = sorted(rng.sample(names, min(len(names), wanted)))
        for name in owners[test_id]:
            shards[name].add(test_id)
    expected = {
        "missing": sorted(test_id for test_id in inventory if not owners[test_id]),
        "duplicates": [
            {"test_id": test_id, "shards": owners[test_id]}
            for test_id in sorted(owners) if len(owners[test_id]) > 1
        ],
        "unknown": [{"test_id": test_id, "shards": owners[test_id]} for test_id in sorted(stale)],
    }
    return inventory, shards, expected


def _dst_invariants(
    report: Mapping[str, Any], inventory: Set[str], shards: Mapping[str, Set[str]]
) -> None:
    assigned: set[str] = set().union(*shards.values())
    assert report["schema"] == SCHEMA and report["shard_count"] == len(shards)
    assert report["inventory_count"] == len(inventory)
    assert report["assignment_count"] == sum(len(tests) for tests in shards.values())
    assert report["missing_count"] == len(report["missing"]) == len(inventory - assigned)
    assert report["unknown_count"] == len(report["unknown"]) == len(assigned - inventory)
    assert report["duplicate_count"] == len(report["duplicates"])
    assert report["ok"] == (not report["missing_count"] + report["duplicate_count"] + report["unknown_count"])
    assert not report["ok"] or report["assignment_count"] == report["inventory_count"]
    for row in report["duplicates"]:
        assert len(row["shards"]) >= 2 and row["shards"] == sorted(set(row["shards"]))
        assert all(row["test_id"] in shards[name] for name in row["shards"])
    rows = report["shards"]
    assert [row["shard"] for row in rows] == sorted(shards)
    assert all(row["test_count"] == len(shards[row["shard"]]) for row in rows)
    for key, count in (("duplicates", "duplicate_count"), ("unknown", "unknown_count")):
        assert sum(row[count] for row in rows) == sum(len(row["shards"]) for row in report[key])


def _dst_argv(
    root: Path, inventory: Set[str], shards: Mapping[str, Set[str]], rng: random.Random
) -> list[str]:
    root.mkdir()
    inventory_path = root / rng.choice(("inventory.txt", "inventory.json"))
    _dst_write_ids(inventory_path, inventory, rng)
    argv = ["--inventory", str(inventory_path)]
    names = sorted(shards)
    split = rng.randint(0, len(names))
    if split:
        table = {name: sorted(shards[name]) for name in names[:split]}
        argv += ["--assignments", _dst_put(root, "assignments.json", json.dumps(table).encode("utf-8"))]
    for name in names[split:]:
        path = root / f"{name}{rng.choice(('.txt', '.json'))}"
        _dst_write_ids(path, shards[name], rng)
        argv += ["--shard", f"{name}={path}"]
    return argv


def _dst_seed(root: Path, seed: int) -> bool:
    rng = random.Random(seed)
    inventory, shards, expected = _dst_case(rng)
    report = build_report(inventory, shards)
    assert {key: report[key] for key in expected} == expected, seed
    _dst_invariants(report, inventory, shards)
    assert canon(build_report(set(sorted(inventory)), dict(reversed(shards.items())))) == canon(report)
    argv = _dst_argv(root / f"seed-{seed}", inventory, shards, rng)
    faulty = any(expected.values())
    code, output, errors = _dst_capture((*argv, "--json", "--strict"))
    assert code == int(faulty) and errors == "", seed
    assert json.loads(output) == {**report, "inventory": argv[1]}, seed
    assert output == canon(json.loads(output)) + "\n"
    return faulty


def _dst_fixture(root: Path) -> list[str]:
    prefix = "tests/test_a.py::test_"
    inventory = _dst_put(root, "inventory.txt", "".join(f"{prefix}{name}\n" for name in "abcde").encode())
    table = {"linux-1": [f"{prefix}a", f"{prefix}b"], "linux-2": [f"{prefix}c", f"{prefix}b"]}
    assignments = _dst_put(root, "assignments.json", json.dumps(table).encode())
    mac = _dst_put(root, "mac.txt", f"{prefix}b\ntests/test_old.py::test_gone\n".encode())
    argv = ["--inventory", inventory, "--assignments", assignments, "--shard", f"mac={mac}"]
    code, output, errors = _dst_capture((*argv, "--json", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["ok"]
    assert report["missing"] == [f"{prefix}d", f"{prefix}e"]
    assert report["duplicates"] == [{"test_id": f"{prefix}b", "shards": ["linux-1", "linux-2", "mac"]}]
    assert report["unknown"] == [{"test_id": "tests/test_old.py::test_gone", "shards": ["mac"]}]
    assert report["shards"][2] == {"shard": "mac", "test_count": 2, "duplicate_count": 1, "unknown_count": 1}
    code, text, errors = _dst_capture(argv)
    assert code == 0 and errors == "" and text.count("\n") == 8
    assert "ok=false inventory_count=5 shard_count=3 assignment_count=6" in text
    assert "missing_count=2 duplicate_count=1 unknown_count=1" in text
    assert f'missing test_id="{prefix}d"\nmissing test_id="{prefix}e"\n' in text
    assert f'duplicate test_id="{prefix}b" shards=["linux-1","linux-2","mac"]\n' in text
    assert 'unknown test_id="tests/test_old.py::test_gone" shards=["mac"]\n' in text
    out = root / "nested" / "report.json"
    assert _dst_capture((*argv, "--json", "--strict", "--out", str(out))) == (1, "", "")
    assert out.read_text(encoding="utf-8") == output
    assert _dst_capture((*argv, "--out", str(out))) == (0, "", "")
    assert out.read_text(encoding="utf-8") == text
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--inventory", "--assignments", "--shard", "--json", "--strict", "--out"))
    return argv


def _dst_truncation(root: Path) -> None:
    ids = [f"tests/test_t.py::test_case[{index}]" for index in range(6)]
    inventory = _dst_put(root, "truncation-inventory.txt", "\n".join(ids).encode())
    first = _dst_put(root, "first.txt", "".join(f"{test_id}\n" for test_id in ids[:3]).encode())
    whole = "".join(f"{test_id}\n" for test_id in ids[3:]).encode()
    argv = ("--inventory", inventory, "--shard", f"first={first}", "--json", "--strict")
    for cut in range(len(ids[5]) + 2):
        second = _dst_put(root, "second.txt", whole[: len(whole) - cut])
        code, output, errors = _dst_capture((*argv, "--shard", f"second={second}"))
        report = json.loads(output)
        assert code == int(cut > 1) and errors == "" and report["ok"] == (cut < 2)
        assert report["missing"] == ([ids[5]] if cut > 1 else [])
        assert report["unknown_count"] == int(1 < cut <= len(ids[5])) and not report["duplicates"]
        assert all(row["shards"] == ["second"] for row in report["unknown"])


def _dst_failing_open(failing: int) -> Callable[..., Any]:
    real_open = Path.open
    calls = itertools.count()

    def opened(path: Path, *args: Any, **kwargs: Any) -> Any:
        if next(calls) == failing:
            raise OSError(f"injected open failure {failing}")
        return real_open(path, *args, **kwargs)

    return opened


def _dst_io_faults(root: Path, argv: Sequence[str]) -> None:
    out = root / "faults" / "report.json"
    faulted = (*argv, "--json", "--strict", "--out", str(out))
    for failing in range(4):
        with patch.object(Path, "open", _dst_failing_open(failing)):
            code, output, errors = _dst_capture(faulted)
        assert code == 2 and output == "" and f"injected open failure {failing}" in errors
        assert not out.exists() and not (out.parent.exists() and list(out.parent.iterdir()))
    with patch.object(Path, "replace", side_effect=OSError("injected replace failure")):
        code, output, errors = _dst_capture(faulted)
    assert code == 2 and output == "" and "injected replace failure" in errors
    assert not out.exists() and not list(out.parent.iterdir())
    with patch.object(Path, "open", _dst_failing_open(4)):
        assert _dst_capture(faulted) == (1, "", "")
    assert json.loads(out.read_text(encoding="utf-8"))["missing_count"] == 2
    limits = ("MAX_INPUT_BYTES", "MAX_SHARDS", "MAX_TESTS", "MAX_ASSIGNMENTS", "MAX_ID_CHARS", "MAX_NAME_CHARS")
    for name in limits:
        with patch(f"{__name__}.{name}", 1):
            code, output, errors = _dst_capture(argv)
        assert code == 2 and output == "" and "error:" in errors, name


def _dst_errors(root: Path, argv: Sequence[str]) -> None:
    base = tuple(argv[:2])
    shard = argv[-1].partition("=")[2]
    good = ("--shard", f"a={shard}")
    cases = (
        base,
        good,
        (*base, "--shard", "noequals"),
        (*base, "--shard", f"={shard}"),
        (*base, "--shard", "a="),
        (*base, "--shard", f" a={shard}"),
        (*base, *good, *good),
        (*base, "--shard", f"a={root / 'absent.txt'}"),
        ("--inventory", str(root / "absent.txt"), *good),
        ("--inventory", _dst_put(root, "empty.txt", b"\n \n"), *good),
        ("--inventory", _dst_put(root, "repeat.txt", b"x\ny\nx\n"), *good),
        ("--inventory", _dst_put(root, "latin.txt", b"\xff\n"), *good),
        ("--inventory", _dst_put(root, "broken.json", b'["x"'), *good),
        ("--inventory", _dst_put(root, "scalar.json", b'"x"'), *good),
        ("--inventory", _dst_put(root, "keyless.json", b'{"ids":["x"]}'), *good),
        ("--inventory", _dst_put(root, "number.json", b'["x",3]'), *good),
        ("--inventory", _dst_put(root, "padded.json", b'["x "]'), *good),
        ("--inventory", _dst_put(root, "blank.json", b'[""]'), *good),
        ("--inventory", _dst_put(root, "deep.json", b"[" * 50_000), *good),
        (*base, "--assignments", _dst_put(root, "list.json", b'[["x"]]')),
        (*base, "--assignments", _dst_put(root, "none.json", b"{}")),
        (*base, "--assignments", _dst_put(root, "hidden.json", b'{"a":["x"],"a":["y"]}')),
        (*base, "--assignments", _dst_put(root, "twice.json", b'{"a":["x","x"]}')),
        (*base, "--assignments", _dst_put(root, "unnamed.json", b'{"":["x"]}')),
        (*base, "--assignments", _dst_put(root, "clash.json", b'{"a":["x"]}'), *good),
        (*base, *good, "--out", base[1]),
        (*base, *good, "--out", shard),
        (*argv, "--out", argv[3]),
        (*base, *good, "--out", str(root)),
    )
    before = [Path(argv[index]).read_bytes() for index in (1, 3)] + [Path(shard).read_bytes()]
    for case in cases:
        code, output, errors = _dst_capture(case)
        assert code == 2 and output == "" and "error:" in errors, case
    assert before == [Path(argv[index]).read_bytes() for index in (1, 3)] + [Path(shard).read_bytes()]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ci-shard-partition-", dir=root) as raw:
        fixture = Path(raw)
        outcomes = [_dst_seed(fixture, seed) for seed in range(DST_SEEDS)]
        assert True in outcomes and False in outcomes
        argv = _dst_fixture(fixture)
        _dst_truncation(fixture)
        _dst_io_faults(fixture, argv)
        _dst_errors(fixture, argv)
    args = build_parser().parse_args(("--inventory", "inventory.txt"))
    assert args.inventory == Path("inventory.txt") and args.assignments is None
    assert args.shard == [] and args.out is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
