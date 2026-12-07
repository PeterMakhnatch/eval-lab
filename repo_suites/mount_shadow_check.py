from __future__ import annotations

import argparse
import errno
import json
import random
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from functools import partial
from io import StringIO
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any

from . import builder, spec
from .rt_common import canon

SCHEMA = 1
DEFAULT_TESTS_TARGET = "/tests"
DEFAULT_SERVICE = "main"
KINDS = ("bind", "tmpfs", "volume")
VISIBLE_STATES = ("image", "provided", "volume")
HIDDEN_REASONS = ("missing-in-source", "source-unreadable", "tmpfs", "volume-nocopy")
VOLUME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
MAX_MOUNTS = 256
MAX_DEPTH = 64
MAX_PATH_CHARS = 4096
MAX_REQUIRED = 20_000
MAX_SUITES = 512
DST_SEED = 20261207
DST_ROUNDS = 48
Parts = tuple[str, ...]
Probe = Callable[[Path], bool]
BUILD_ONLY: frozenset[Parts] = frozenset({("Dockerfile",), (".dockerignore",)})


@dataclass(frozen=True)
class Mount:
    target: Parts
    kind: str
    source: str
    origin: str
    nocopy: bool = False


@dataclass(frozen=True)
class Suite:
    name: str
    files: tuple[Parts, ...]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.mount_shadow_check",
        description="Report required verifier files hidden by runtime bind mounts.",
    )
    parser.add_argument("task_dirs", nargs="*", type=Path, metavar="TASK_DIR", help="task directories; default: built-in suites")
    parser.add_argument("--task", help="check only this built-in task")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), help="built-in mode filter")
    parser.add_argument("-v", "--volume", action="append", default=[], metavar="SPEC", help="runtime mount [SOURCE:]TARGET[:OPTIONS]")
    parser.add_argument("--tmpfs", action="append", default=[], metavar="TARGET", help="runtime tmpfs mount target")
    parser.add_argument("--compose", action="append", default=[], type=Path, metavar="JSON", help="compose JSON with service volumes")
    parser.add_argument("--service", default=DEFAULT_SERVICE, help="compose service to read")
    parser.add_argument("--tests-target", default=DEFAULT_TESTS_TARGET, help="container path of the verifier files")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a file is hidden")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _join(parts: Parts) -> str:
    return "/" + "/".join(parts)


def _components(raw: str, what: str) -> Parts:
    if not raw.startswith("/") or len(raw) > MAX_PATH_CHARS or "\0" in raw:
        raise ValueError(f"{what} must be an absolute container path: {raw!r}")
    parts = tuple(part for part in raw.split("/") if part not in ("", "."))
    if not parts or ".." in parts or len(parts) > MAX_DEPTH:
        raise ValueError(f"{what} must be a normalized path below /: {raw!r}")
    return parts


def _parse_short(raw: str, origin: str, base: Path) -> Mount:
    fields = raw.split(":")
    if not 1 <= len(fields) <= 3 or not all(fields[:2]):
        raise ValueError(f"{origin}: expected [SOURCE:]TARGET[:OPTIONS], got {raw!r}")
    if len(fields) == 1:
        return Mount(_components(fields[0], f"{origin} target"), "volume", "", origin)
    source, target = fields[0], _components(fields[1], f"{origin} target")
    if source.startswith(("/", ".")):
        return Mount(target, "bind", str(base / source), origin)
    if VOLUME_NAME.fullmatch(source) is None:
        raise ValueError(f"{origin}: invalid bind source or volume name: {source!r}")
    options = fields[2].split(",") if len(fields) == 3 else []
    return Mount(target, "volume", source, origin, "nocopy" in options)


def _parse_long(item: Mapping[str, Any], origin: str, base: Path) -> Mount:
    kind, source, raw_target = item.get("type"), item.get("source", ""), item.get("target")
    if kind not in KINDS or not isinstance(source, str) or not isinstance(raw_target, str):
        raise ValueError(f"{origin}: expected type {'|'.join(KINDS)} with string source and target")
    target = _components(raw_target, f"{origin} target")
    if kind == "tmpfs":
        return Mount(target, kind, "", origin)
    if kind == "bind":
        if not source:
            raise ValueError(f"{origin}: bind mount needs a source")
        return Mount(target, kind, str(base / source), origin)
    if source and VOLUME_NAME.fullmatch(source) is None:
        raise ValueError(f"{origin}: invalid volume name: {source!r}")
    options = item.get("volume")
    return Mount(target, kind, source, origin, isinstance(options, dict) and options.get("nocopy") is True)


def _compose_mounts(path: Path, service: str, label: str) -> list[Mount] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: compose input must be JSON (`docker compose config --format json`): {exc}") from exc
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        raise ValueError(f"{path}: compose input needs a services mapping")
    if service not in services:
        return None
    entry = services[service]
    volumes = entry.get("volumes", []) if isinstance(entry, dict) else None
    if not isinstance(volumes, list) or len(volumes) > MAX_MOUNTS:
        raise ValueError(f"{path}: service {service} needs a volumes list of at most {MAX_MOUNTS}")
    mounts: list[Mount] = []
    for index, item in enumerate(volumes, 1):
        origin = f"{label}:{service}#{index}"
        if isinstance(item, str):
            mounts.append(_parse_short(item, origin, path.parent))
        elif isinstance(item, dict):
            mounts.append(_parse_long(item, origin, path.parent))
        else:
            raise ValueError(f"{origin}: volume entry must be a string or a mapping")
    return mounts


def _merge(groups: Sequence[Sequence[Mount]]) -> tuple[Mount, ...]:
    table: dict[Parts, Mount] = {}
    for group in groups:
        seen: dict[Parts, str] = {}
        for mount in group:
            if mount.target in seen:
                raise ValueError(f"duplicate mount target {_join(mount.target)}: {seen[mount.target]} and {mount.origin}")
            seen[mount.target] = mount.origin
            table[mount.target] = mount
    if len(table) > MAX_MOUNTS:
        raise ValueError(f"too many runtime mounts: {len(table)} > {MAX_MOUNTS}")
    return tuple(table[target] for target in sorted(table))


def collect_mounts(
    volumes: Sequence[str] = (), tmpfs: Sequence[str] = (), compose: Sequence[Path] = (),
    service: str = DEFAULT_SERVICE, base: Path | None = None,
) -> tuple[Mount, ...]:
    if max(len(volumes), len(tmpfs), len(compose)) > MAX_MOUNTS:
        raise ValueError(f"too many runtime mount options; limit is {MAX_MOUNTS}")
    root = Path.cwd() if base is None else base
    groups: list[list[Mount]] = []
    defined = not compose
    for index, path in enumerate(compose, 1):
        group = _compose_mounts(path, service, f"compose#{index}")
        defined = defined or group is not None
        groups.append(group or [])
    if not defined:
        raise ValueError(f"service {service!r} is not defined in any compose input")
    flags = [_parse_short(raw, f"volume#{index}", root) for index, raw in enumerate(volumes, 1)]
    flags.extend(Mount(_components(raw, f"tmpfs#{index} target"), "tmpfs", "", f"tmpfs#{index}")
                 for index, raw in enumerate(tmpfs, 1))
    groups.append(flags)
    mounts = _merge(groups)
    assert len({mount.origin for mount in mounts}) == len(mounts)
    return mounts


def _required(rels: Iterable[Parts]) -> tuple[Parts, ...]:
    files = sorted(rel for rel in rels if rel not in BUILD_ONLY and "__pycache__" not in rel)
    if any(len(rel) > MAX_DEPTH for rel in files):
        raise ValueError(f"required verifier file is nested deeper than {MAX_DEPTH} components")
    assert all(files) and len(files) == len(set(files))
    return tuple(files)


def _builtin_suites(task: str | None, mode: str) -> tuple[Suite, ...]:
    contents = tuple(content for content in builder.all_contents() if task is None or content.name == task)
    if not contents:
        raise ValueError(f"unknown task: {task}")
    modes = spec.MODES if mode == "all" else (mode,)
    suites: list[Suite] = []
    pairs = [(content, value) for content in contents for value in modes if value in content.modes]
    for content, value in pairs:
        rels = (PurePosixPath(rel).parts for rel in builder.render_task(content, value, builder.DEFAULT_TOKEN_SEED))
        suites.append(Suite(spec.task_dir_name(content, value), _required(rel[1:] for rel in rels if rel[0] == "tests")))
    if not suites:
        raise ValueError("no suites match the task and mode filters")
    return tuple(suites)


def _dir_suite(task_dir: Path) -> Suite:
    tests = task_dir / "tests"
    if not tests.is_dir():
        raise ValueError(f"{task_dir}: missing tests directory")
    found = list(islice(tests.rglob("*"), MAX_REQUIRED + 1))
    if len(found) > MAX_REQUIRED:
        raise ValueError(f"{tests}: more than {MAX_REQUIRED} entries")
    files = _required(path.relative_to(tests).parts for path in found if path.is_file())
    if not files:
        raise ValueError(f"{tests}: no required verifier files")
    return Suite(task_dir.resolve().name, files)


def load_suites(task_dirs: Sequence[Path], task: str | None, mode: str | None) -> tuple[Suite, ...]:
    if not task_dirs:
        suites = _builtin_suites(task, mode or "all")
    elif task is not None or mode is not None:
        raise ValueError("--task and --mode select built-in suites; do not combine them with TASK_DIR")
    else:
        suites = tuple(_dir_suite(task_dir) for task_dir in task_dirs)
    if len(suites) > MAX_SUITES or len({suite.name for suite in suites}) != len(suites):
        raise ValueError(f"suite names must be unique and at most {MAX_SUITES}")
    return suites


def _covering(table: Mapping[Parts, Mount], path: Parts) -> Mount | None:
    assert 0 < len(path) <= 2 * MAX_DEPTH
    for depth in range(len(path), 0, -1):
        mount = table.get(path[:depth])
        if mount is not None:
            return mount
    return None


def _state(mount: Mount | None, path: Parts, probe: Probe) -> str:
    if mount is None:
        return "image"
    assert path[: len(mount.target)] == mount.target
    if mount.kind == "tmpfs":
        return "tmpfs"
    if mount.kind == "volume":
        return "volume-nocopy" if mount.nocopy else "volume"
    try:
        present = probe(Path(mount.source).joinpath(*path[len(mount.target):]))
    except OSError:
        return "source-unreadable"
    return "provided" if present else "missing-in-source"


def _suite_report(
    suite: Suite, table: Mapping[Parts, Mount], root: Parts, probe: Probe, hides: dict[str, int]
) -> dict[str, Any]:
    assert len(suite.files) <= MAX_REQUIRED
    counts = dict.fromkeys(VISIBLE_STATES, 0)
    hidden: list[dict[str, str]] = []
    for rel in suite.files:
        path = root + rel
        mount = _covering(table, path)
        state = _state(mount, path, probe)
        if state in counts:
            counts[state] += 1
            continue
        assert mount is not None and state in HIDDEN_REASONS
        hides[mount.origin] += 1
        hidden.append({"path": _join(path), "reason": state, "mount": mount.origin, "kind": mount.kind,
                       "source": mount.source, "target": _join(mount.target)})
    assert sum(counts.values()) + len(hidden) == len(suite.files)
    return {"name": suite.name, "ok": not hidden, "required": len(suite.files), **counts, "hidden": hidden}


def build_report(
    suites: Sequence[Suite], mounts: Sequence[Mount], tests_target: str = DEFAULT_TESTS_TARGET,
    probe: Probe = Path.is_file,
) -> dict[str, Any]:
    assert 0 < len(suites) <= MAX_SUITES and len(mounts) <= MAX_MOUNTS
    root = _components(tests_target, "tests target")
    table = {mount.target: mount for mount in mounts}
    hides = {mount.origin: 0 for mount in mounts}
    assert len(table) == len(hides) == len(mounts)
    rows = [_suite_report(suite, table, root, probe, hides) for suite in sorted(suites, key=lambda suite: suite.name)]
    hidden = sum(len(row["hidden"]) for row in rows)
    assert hidden == sum(hides.values())
    return {
        "schema": SCHEMA,
        "ok": hidden == 0,
        "tests_target": _join(root),
        "mounts": [
            {"origin": mount.origin, "kind": mount.kind, "source": mount.source,
             "target": _join(mount.target), "nocopy": mount.nocopy, "hidden_files": hides[mount.origin]}
            for mount in mounts
        ],
        "suites": rows,
        "suites_checked": len(rows),
        "required_files": sum(row["required"] for row in rows),
        "hidden_files": hidden,
    }


def _describe(row: Mapping[str, Any], origin: str) -> str:
    return f"{origin} {row['kind']} {row['source'] or '-'} -> {row['target']}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Mount shadow check tests_target={report['tests_target']}"]
    for mount in report["mounts"]:
        lines.append(f"mount {_describe(mount, mount['origin'])} hidden_files={mount['hidden_files']}")
    for suite in report["suites"]:
        counts = " ".join(f"{key}={suite[key]}" for key in ("required", *VISIBLE_STATES))
        lines.append(f"{'PASS' if suite['ok'] else 'FAIL'} {suite['name']} {counts} hidden={len(suite['hidden'])}")
        for row in suite["hidden"]:
            lines.append(f"  hidden {row['path']} by {_describe(row, row['mount'])} ({row['reason']})")
    totals = ("ok", "suites_checked", "required_files", "hidden_files")
    lines.append(" ".join(f"{key}={report[key]}" for key in totals))
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        suites = load_suites(args.task_dirs, args.task, args.mode)
        mounts = collect_mounts(args.volume, args.tmpfs, args.compose, args.service)
        report = build_report(suites, mounts, args.tests_target)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is None:
        sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _raises(action: Callable[[], object]) -> str:
    try:
        action()
    except ValueError as exc:
        return str(exc)
    raise AssertionError("expected ValueError")


def _write_tree(root: Path, files: Iterable[Parts]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for parts in files:
        path = root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("/".join(parts), encoding="utf-8")
    return root


def _check(suite: Suite, root: Path, volumes: Sequence[str], tmpfs: Sequence[str] = ()) -> dict[str, Any]:
    return build_report((suite,), collect_mounts(volumes, tmpfs, base=root))


def _hidden(report: Mapping[str, Any]) -> set[tuple[str, str, str]]:
    rows = [row for suite in report["suites"] for row in suite["hidden"]]
    found = {(row["path"], row["mount"], row["reason"]) for row in rows}
    assert len(found) == len(rows) == report["hidden_files"]
    return found


def _faulty_probe(denied: frozenset[Path], path: Path) -> bool:
    if path in denied:
        raise PermissionError(errno.EACCES, "injected fault", str(path))
    return path.is_file()


def _dst_parse(root: Path) -> None:
    assert _components("/tests//repo_suites/./", "target") == ("tests", "repo_suites")
    for raw in ("", "tests", "/", "/.", "/tests/../etc", "/a\0b", "/" + "a/" * (MAX_DEPTH + 1)):
        assert "target" in _raises(lambda raw=raw: _components(raw, "target"))
    bind = _parse_short("./empty:/tests/:ro", "volume#1", root)
    assert bind == Mount(("tests",), "bind", str(root / "empty"), "volume#1")
    named = _parse_short("cache:/tests/repo_suites:ro,nocopy", "volume#2", root)
    assert named == Mount(("tests", "repo_suites"), "volume", "cache", "volume#2", True)
    assert _parse_short("/tests", "volume#3", root) == Mount(("tests",), "volume", "", "volume#3")
    for raw in ("", ":/tests", "/src:", "/a:/b:ro:rw", "bad name:/tests", "/src:tests", "tests"):
        assert "volume#4" in _raises(lambda raw=raw: _parse_short(raw, "volume#4", root))
    assert _parse_long({"type": "bind", "source": "data", "target": "/tests"}, "c#1", root).source == str(root / "data")
    volume = {"type": "volume", "source": "cache", "target": "/tests", "volume": {"nocopy": True}}
    assert _parse_long(volume, "c#2", root).nocopy
    for item in ({"type": "npipe", "target": "/tests"}, {"type": "bind", "target": "/tests"},
                 {"type": "bind", "source": 1, "target": "/tests"}, {"type": "tmpfs"},
                 {"type": "volume", "source": "a b", "target": "/tests"}):
        assert "c#4" in _raises(lambda item=item: _parse_long(item, "c#4", root))
    assert "duplicate mount target /tests" in _raises(lambda: collect_mounts(("./a:/tests", "./b:/tests/."), base=root))
    ordered = collect_mounts(("./b:/tests/b", "./a:/tests"), ("/logs",), base=root)
    assert [mount.origin for mount in ordered] == ["tmpfs#1", "volume#2", "volume#1"]


def _dst_shadow(root: Path, suite: Suite) -> None:
    _write_tree(root / "full", suite.files)
    empty = _write_tree(root / "empty", ())
    inner = {_join(("tests", *rel)) for rel in suite.files if rel[0] == "repo_suites"}
    outer = {_join(("tests", *rel)) for rel in suite.files} - inner
    assert inner and "/tests/test.sh" in outer and not any(rel in BUILD_ONLY for rel in suite.files)
    clean = _check(suite, root, ())
    assert clean["ok"] and not clean["mounts"] and clean["suites"][0]["image"] == len(suite.files)
    near = ("./logs:/logs", "./logs/verifier:/logs/verifier", "./empty:/tests/repo", "./empty:/test")
    unrelated = _check(suite, root, near, ("/tmp", "/tests/repo_suites.d"))
    assert unrelated["ok"] and len(unrelated["mounts"]) == 6 and unrelated["suites"][0]["image"] == len(suite.files)
    shadow = _check(suite, root, ("./empty:/tests/",))
    assert _hidden(shadow) == {(path, "volume#1", "missing-in-source") for path in inner | outer}
    assert shadow["mounts"][0]["hidden_files"] == len(suite.files) and shadow["mounts"][0]["source"] == str(empty)
    nested = _check(suite, root, ("./full:/tests", "./empty:/tests/repo_suites"))
    assert _hidden(nested) == {(path, "volume#2", "missing-in-source") for path in inner}
    assert nested["suites"][0]["provided"] == len(outer) and nested["mounts"][1]["hidden_files"] == len(inner)
    swapped = _check(suite, root, ("./empty:/tests/repo_suites", "./full:/tests"))
    assert _hidden(swapped) == {(path, "volume#1", "missing-in-source") for path in inner}
    restored = _check(suite, root, ("./empty:/tests", "./full/repo_suites:/tests/repo_suites", "./full/test.sh:/tests/test.sh"))
    assert _hidden(restored) == {(path, "volume#1", "missing-in-source") for path in outer - {"/tests/test.sh"}}
    assert restored["suites"][0]["provided"] == len(inner) + 1
    single = _check(suite, root, ("./absent:/tests/test.sh", "./full:/tests/test.sh/deeper"))
    assert _hidden(single) == {("/tests/test.sh", "volume#1", "missing-in-source")}
    tmpfs = _check(suite, root, ("cache:/tests/repo_suites",), ("/tests",))
    assert _hidden(tmpfs) == {(path, "tmpfs#1", "tmpfs") for path in outer} and tmpfs["suites"][0]["volume"] == len(inner)
    nocopy = _check(suite, root, ("cache:/tests/repo_suites:ro,nocopy",), ("/tests",))
    assert _hidden(nocopy) == {(path, "tmpfs#1", "tmpfs") for path in outer} | {(path, "volume#1", "volume-nocopy") for path in inner}


def _dst_model_round(rng: random.Random, root: Path, suite: Suite, targets: Sequence[str]) -> None:
    chosen = rng.sample(targets, rng.randint(0, 5))
    volumes: list[str] = []
    tmpfs: list[str] = []
    hiding: dict[PurePosixPath, bool] = {}
    for index, target in enumerate(chosen):
        variant = rng.choice(("full", "empty", "tmpfs", "volume", "nocopy"))
        hiding[PurePosixPath(target)] = variant in ("empty", "tmpfs", "nocopy")
        below = PurePosixPath(target).parts[2:] if target.startswith("/t/") else ()
        if variant == "tmpfs":
            tmpfs.append(target)
        elif variant in ("full", "empty"):
            source = (root / "full").joinpath(*below) if variant == "full" else root / "empty"
            volumes.append(f"{source}:{target}")
        else:
            volumes.append(f"vol{index}:{target}" + (":nocopy" if variant == "nocopy" else ""))
    expected = set()
    for rel in suite.files:
        path = PurePosixPath("/t", *rel)
        covering = [target for target in hiding if target == path or target in path.parents]
        winner = max(covering, key=lambda target: len(target.parts), default=None)
        if winner is not None and hiding[winner]:
            expected.add((path.as_posix(), winner.as_posix()))
    rng.shuffle(volumes)
    rng.shuffle(tmpfs)
    report = build_report((suite,), collect_mounts(volumes, tmpfs, base=root), "/t")
    assert {(row["path"], row["target"]) for row in report["suites"][0]["hidden"]} == expected
    assert report["ok"] == (not expected) and sum(mount["hidden_files"] for mount in report["mounts"]) == len(expected)


def _dst_model(root: Path) -> None:
    files: tuple[Parts, ...] = (("a",), ("b", "c"), ("b", "c2"), ("b", "cc", "d"), ("e", "f", "g"), ("ee",))
    targets = ("/t", "/t/a", "/t/b", "/t/b/c", "/t/b/cc", "/t/b/cc/d", "/t/e", "/t/e/f", "/t/ee", "/t/e/f/g/h", "/tt", "/x/b", "/b")
    suite = Suite("model", _required(files))
    _write_tree(root / "full", files)
    _write_tree(root / "empty", ())
    rng = random.Random(DST_SEED)
    for _ in range(DST_ROUNDS):
        _dst_model_round(rng, root, suite, targets)


def _dst_faults(root: Path, suite: Suite) -> None:
    rng = random.Random(DST_SEED)
    full = root / "full"
    mounts = collect_mounts(("./full:/tests",), base=root)
    assert build_report((suite,), mounts)["ok"]
    for _ in range(8):
        broken = rng.sample(suite.files, rng.randint(1, len(suite.files)))
        denied = frozenset(full.joinpath(*rel) for rel in broken)
        report = build_report((suite,), mounts, probe=partial(_faulty_probe, denied))
        assert _hidden(report) == {(_join(("tests", *rel)), "volume#1", "source-unreadable") for rel in broken}
        assert report["suites"][0]["provided"] == len(suite.files) - len(broken)
    removed = rng.sample(suite.files, 2)
    partial_tree = _write_tree(root / "partial", (rel for rel in suite.files if rel not in removed))
    report = _check(suite, root, (f"{partial_tree}:/tests",))
    assert _hidden(report) == {(_join(("tests", *rel)), "volume#1", "missing-in-source") for rel in removed}


def _dst_compose(root: Path, suite: Suite, select: tuple[str, ...]) -> None:
    inner = {_join(("tests", *rel)) for rel in suite.files if rel[0] == "repo_suites"}
    base, override = root / "base.json", root / "override.json"
    full = {"type": "bind", "source": str(root / "full"), "target": "/tests", "bind": {"create_host_path": True}}
    volumes = [full, "./empty:/tests/repo_suites:ro", {"type": "tmpfs", "target": "/tmp"}]
    base.write_text(canon({"services": {"main": {"volumes": volumes}, "seat": {"image": "x"}}}), encoding="utf-8")
    cache = {"type": "volume", "source": "cache", "target": "/tests/repo_suites", "volume": {"nocopy": True}}
    override.write_text(canon({"services": {"main": {"volumes": [cache]}}}), encoding="utf-8")
    first = build_report((suite,), collect_mounts(compose=(base,)))
    assert _hidden(first) == {(path, "compose#1:main#2", "missing-in-source") for path in inner}
    flags = ("./full/repo_suites:/tests/repo_suites/",)
    merged = build_report((suite,), collect_mounts(flags, compose=(base, override), base=root))
    assert merged["ok"] and [mount["origin"] for mount in merged["mounts"]] == ["compose#1:main#1", "volume#1", "compose#1:main#3"]
    layered = build_report((suite,), collect_mounts(compose=(base, override)))
    assert _hidden(layered) == {(path, "compose#2:main#1", "volume-nocopy") for path in inner}
    assert collect_mounts(compose=(override, base), service="seat") == ()
    code, output, errors = _capture((*select, "--compose", str(base), "--compose", str(override), "--strict"))
    assert code == 1 and not errors and "by compose#2:main#1 volume cache -> /tests/repo_suites (volume-nocopy)" in output
    faulty = root / "faulty.json"
    payloads = ("{", "[]", "services:\n  main: {}\n", '{"services":[]}', '{"services":{"main":[]}}',
                '{"services":{"main":{"volumes":{}}}}', '{"services":{"main":{"volumes":[1]}}}',
                '{"services":{"main":{"volumes":["a:b:c:d"]}}}', '{"services":{"other":{}}}',
                '{"services":{"main":{"volumes":["/a:/tests","/b:/tests"]}}}', "")
    for payload in payloads:
        faulty.write_text(payload, encoding="utf-8")
        code, output, errors = _capture((*select, "--compose", str(faulty)))
        assert code == 2 and not output and "error:" in errors, payload
    faulty.write_bytes(b"\xff\xfe{")
    for path in (faulty, root / "absent.json", root):
        code, output, errors = _capture((*select, "--compose", str(path)))
        assert code == 2 and not output and "error:" in errors


def _dst_cli(root: Path, content: spec.TaskContent, mode: str, select: tuple[str, ...]) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and not errors and all(flag in output for flag in ("--volume", "--tmpfs", "--compose", "--strict", "--json", "--out"))
    shadow = (*select, "--volume", f"{root / 'empty'}:/tests")
    code, output, errors = _capture((*shadow, "--json"))
    report = json.loads(output)
    assert code == 0 and not errors and output == canon(report) + "\n"
    assert not report["ok"] and report["suites_checked"] == 1 and report["hidden_files"] == report["required_files"]
    assert _capture((*shadow, "--json", "--strict")) == (1, output, "")
    code, clean, errors = _capture((*select, "--json", "--strict"))
    assert code == 0 and not errors and json.loads(clean)["ok"]
    target = root / "report" / "shadow.json"
    assert _capture((*shadow, "--json", "--strict", "--out", str(target))) == (1, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _capture(shadow)
    line = f"  hidden /tests/test.sh by volume#1 bind {root / 'empty'} -> /tests (missing-in-source)"
    assert code == 0 and not errors and line in text.split("\n") and text.endswith(f" hidden_files={report['hidden_files']}\n")
    moved = (*select, "--tests-target", "/srv/tests/", "--json", "--strict")
    assert _capture((*moved, "-v", f"{root / 'empty'}:/tests"))[0] == 0
    assert _capture((*moved, "--tmpfs", "/srv"))[0] == 1
    builder.write_task(content, mode, root / "tree", token_seed=builder.DEFAULT_TOKEN_SEED, overwrite=False)
    task_dir = root / "tree" / spec.task_dir_name(content, mode)
    cache = _write_tree(task_dir / "tests" / "__pycache__", (("stale.pyc",),))
    on_disk = (str(task_dir), "--volume", f"{task_dir / 'tests'}:/tests", "--json", "--strict")
    code, output, errors = _capture(on_disk)
    assert code == 0 and not errors and cache.is_dir()
    disk = json.loads(output)["suites"][0]
    assert disk["name"] == task_dir.name and disk["provided"] == disk["required"] == report["required_files"]
    code, output, errors = _capture((*on_disk, "--tmpfs", "/tests/repo_suites"))
    assert code == 1 and {row["mount"] for row in json.loads(output)["suites"][0]["hidden"]} == {"tmpfs#1"}
    bad = (
        ("--task", "not-a-real-suite"), ("--mode", "invalid"), (*select, "--volume", "tests"),
        (*select, "--volume", "./a:/t", "--volume", "./b:/t"), (*select, "--tests-target", "tests"),
        (*select, "--tmpfs", "/"), (*select, "--out", str(target / "nested.json")),
        (str(task_dir), "--task", content.name), (str(task_dir), str(task_dir)),
        (str(root / "missing"),), (str(root / "empty"),), (*select, "--compose", str(root / "base.json"), "--service", "none"),
    )
    for argv in bad:
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    content = builder.all_contents()[0]
    mode = content.modes[0]
    select = ("--task", content.name, "--mode", mode)
    suite, = load_suites((), content.name, mode)
    assert suite.name == spec.task_dir_name(content, mode) and len(suite.files) >= 5
    with tempfile.TemporaryDirectory(prefix="rs-mount-shadow-", dir=root) as raw:
        work = Path(raw)
        _dst_parse(work)
        _dst_shadow(work, suite)
        _dst_faults(work, suite)
        _dst_compose(work, suite, select)
        _dst_cli(work, content, mode, select)
    with tempfile.TemporaryDirectory(prefix="rs-mount-model-", dir=root) as raw:
        _dst_model(Path(raw))
    args = build_parser().parse_args(())
    assert not (args.task_dirs or args.volume or args.tmpfs or args.compose or args.strict or args.json or args.out)
    assert (args.service, args.tests_target, args.task, args.mode) == (DEFAULT_SERVICE, DEFAULT_TESTS_TARGET, None, None)


if __name__ == "__main__":
    raise SystemExit(main())
