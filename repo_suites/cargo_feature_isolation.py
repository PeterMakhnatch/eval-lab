from __future__ import annotations

import argparse
import io
import json
import math
import subprocess
import tomllib
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path
from random import Random
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_MEMBERS = 256
MAX_ENTRIES = 512
MAX_FEATURE_STEPS = 65536
MAX_MANIFEST_BYTES = 1 << 20
MAX_DETAIL_CHARS = 400
MAX_CANDIDATES = 32
DEFAULT_TIMEOUT = 600.0
DEFAULT_MAX_PROBES = 64
DEP_TABLES = (("dependencies", "normal"), ("build-dependencies", "build"))
OK_STATUSES = frozenset({"isolated", "isolated_ok"})
STATUSES = OK_STATUSES | {"exposed", "feature_dependent", "isolated_failure", "unknown"}
DST_SEEDS = tuple(range(16))
Runner = Callable[[tuple[str, ...]], tuple[int, str]]
Item = tuple[str, str, str]
Context = tuple[Path, dict[str, Any], dict[Path, str]]


@dataclass(frozen=True)
class Dep:
    key: str
    kind: str
    package: str
    optional: bool
    default: bool
    features: tuple[str, ...]
    member: str | None


@dataclass(frozen=True)
class Member:
    name: str
    manifest: str
    deps: tuple[Dep, ...]
    features: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class Workspace:
    root: Path
    resolver: str
    members: tuple[Member, ...]


@dataclass
class _Activation:
    merge_kinds: bool
    reached: set[str] = field(default_factory=set)
    features: set[tuple[str, str]] = field(default_factory=set)
    active: set[tuple[str, str]] = field(default_factory=set)
    weak: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    requests: dict[tuple[str, str], dict[str, set[str]]] = field(default_factory=dict)


def _load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        data = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise ValueError(f"{path} exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{where}: expected a list of strings")
    if len(value) > MAX_ENTRIES:
        raise ValueError(f"{where}: more than {MAX_ENTRIES} entries")
    return tuple(value)


def _table(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > MAX_ENTRIES:
        raise ValueError(f"{where}: expected a table with at most {MAX_ENTRIES} entries")
    return value


def _member_dirs(root: Path, workspace: dict[str, Any], has_package: bool) -> list[Path]:
    excluded = {(root / item).resolve() for item in _strings(workspace.get("exclude", []), "exclude")}
    found: set[Path] = {root} if has_package else set()
    for pattern in _strings(workspace.get("members", []), "workspace.members"):
        globbed = any(char in pattern for char in "*?[")
        matches = sorted(root.glob(pattern)) if globbed else [root / pattern]
        for match in matches[: MAX_MEMBERS + 1]:
            if (match / "Cargo.toml").is_file():
                found.add(match.resolve())
            elif not globbed:
                raise ValueError(f"workspace member {pattern} has no Cargo.toml")
        if len(found) > MAX_MEMBERS:
            raise ValueError(f"more than {MAX_MEMBERS} workspace members")
    return sorted(found - excluded)


def _dep(key: str, raw: Any, kind: str, base: Path, context: Context) -> Dep:
    root, inherited, names = context
    source: dict[str, Any] = {"version": raw} if isinstance(raw, str) else _table(raw, key)
    features = list(_strings(source.get("features", []), f"{key}.features"))
    optional = source.get("optional", False)
    if source.get("workspace") is True:
        if key not in inherited:
            raise ValueError(f"dependency {key} inherits a missing workspace dependency")
        entry = inherited[key]
        source = {"version": entry} if isinstance(entry, str) else _table(entry, f"workspace {key}")
        features.extend(_strings(source.get("features", []), f"workspace {key}.features"))
        base = root
    default = source.get("default-features", source.get("default_features", True))
    package, path = source.get("package", key), source.get("path")
    if not isinstance(package, str) or not isinstance(path, str | None) or {type(optional), type(default)} != {bool}:
        raise ValueError(f"dependency {key}: malformed package, path, optional or default-features")
    member = names.get((base / path).resolve()) if path is not None else None
    return Dep(key, kind, package, optional, default, tuple(sorted(set(features))), member)


def _member(directory: Path, data: dict[str, Any], context: Context) -> Member:
    root, _, names = context
    name = names[directory]
    targets = _table(data.get("target", {}), f"{name}.target")
    tables = [data, *(_table(targets[cfg], f"{name}.target.{cfg}") for cfg in sorted(targets))]
    entries = [(kind, key, deps[key]) for table in tables[:MAX_ENTRIES] for section, kind in DEP_TABLES
               for deps in (_table(table.get(section, {}), f"{name}.{section}"),) for key in sorted(deps)]
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"{name}: more than {MAX_ENTRIES} dependencies")
    merged: dict[tuple[str, str], Dep] = {}
    for kind, key, raw in entries:
        dep, prior = _dep(key, raw, kind, directory, context), merged.get((kind, key))
        if prior is not None:
            if (prior.package, prior.member) != (dep.package, dep.member):
                raise ValueError(f"dependency {key} names different packages across targets")
            dep = replace(dep, optional=prior.optional and dep.optional, default=prior.default or dep.default,
                          features=tuple(sorted({*prior.features, *dep.features})))
        merged[(kind, key)] = dep
    table = _table(data.get("features", {}), f"{name}.features")
    features = {key: _strings(value, f"{name}.features.{key}") for key, value in table.items()}
    manifest = directory / "Cargo.toml"
    relative = manifest.relative_to(root) if manifest.is_relative_to(root) else manifest
    return Member(name, str(relative), tuple(merged[key] for key in sorted(merged)), features)


def load_workspace(root: Path) -> Workspace:
    root = root.resolve()
    manifest = _load_toml(root / "Cargo.toml")
    workspace = manifest.get("workspace")
    if not isinstance(workspace, dict):
        raise ValueError(f"{root / 'Cargo.toml'} has no [workspace] table")
    dirs = _member_dirs(root, workspace, "package" in manifest)
    if not dirs:
        raise ValueError(f"{root / 'Cargo.toml'} declares no members")
    manifests = {d: manifest if d == root else _load_toml(d / "Cargo.toml") for d in dirs}
    names: dict[Path, str] = {}
    for directory, data in manifests.items():
        package = data.get("package")
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str) or not name:
            raise ValueError(f"{directory / 'Cargo.toml'} has no package name")
        if name in names.values():
            raise ValueError(f"duplicate workspace package name: {name}")
        names[directory] = name
    inherited = _table(workspace.get("dependencies", {}), "workspace.dependencies")
    context = (root, inherited, names)
    members = tuple(sorted((_member(d, manifests[d], context) for d in dirs), key=lambda m: m.name))
    resolver = workspace.get("resolver")
    if resolver is None:
        edition = _table(manifest.get("package", {}), "package").get("edition")
        resolver = "2" if isinstance(edition, str) and edition >= "2021" else "1"
    if resolver not in ("1", "2", "3"):
        raise ValueError(f"unsupported workspace resolver: {resolver!r}")
    return Workspace(root, resolver, members)


def _group(dep: Dep, state: _Activation) -> tuple[str, str]:
    return dep.package, "normal" if state.merge_kinds else dep.kind


def _apply(state: _Activation, member: Member, dep: Dep, feature: str) -> list[Item]:
    if dep.member is not None:
        return [("reach", dep.member, ""), ("feat", dep.member, feature)]
    sources = state.requests.setdefault(_group(dep, state), {}).setdefault(feature, set())
    sources.add(member.name)
    return []


def _activate_dep(state: _Activation, member: Member, key: str) -> list[Item]:
    deps = [dep for dep in member.deps if dep.key == key]
    if not deps:
        raise ValueError(f"{member.name}: feature names unknown dependency {key}")
    if (member.name, key) in state.active:
        return []
    state.active.add((member.name, key))
    pending = sorted(state.weak.pop((member.name, key), set()))
    items: list[Item] = []
    for dep in deps:
        defaults = ("default",) if dep.default else ()
        for feature in (*defaults, *dep.features, *pending):
            items.extend(_apply(state, member, dep, feature))
    return items


def _feature_items(state: _Activation, member: Member, feature: str) -> list[Item]:
    if (member.name, feature) in state.features:
        return []
    state.features.add((member.name, feature))
    if feature not in member.features:
        if feature == "default":
            return []
        if any(dep.key == feature and dep.optional for dep in member.deps):
            return [("dep", member.name, feature)]
        raise ValueError(f"{member.name}: unknown feature {feature}")
    return [("dep", member.name, value.removeprefix("dep:")) if value.startswith("dep:")
            else ("weak", member.name, value.replace("?/", "/", 1)) if "?/" in value
            else ("strong" if "/" in value else "feat", member.name, value)
            for value in member.features[feature]]


def _step(state: _Activation, member: Member, kind: str, value: str) -> list[Item]:
    if kind == "reach":
        if member.name in state.reached:
            return []
        state.reached.add(member.name)
        deps: list[Item] = [("dep", member.name, dep.key) for dep in member.deps if not dep.optional]
        return [*deps, ("feat", member.name, "default")]
    if kind == "feat":
        return _feature_items(state, member, value)
    if kind == "dep":
        return _activate_dep(state, member, value)
    assert kind in ("weak", "strong"), kind
    key, _, feature = value.partition("/")
    if kind == "weak" and (member.name, key) not in state.active:
        state.weak.setdefault((member.name, key), set()).add(feature)
        return []
    items = _activate_dep(state, member, key)
    for dep in member.deps:
        if dep.key == key:
            items.extend(_apply(state, member, dep, feature))
    return items


def _activate(workspace: Workspace, roots: Sequence[str]) -> _Activation:
    members = {member.name: member for member in workspace.members}
    state = _Activation(merge_kinds=workspace.resolver == "1")
    queue: deque[Item] = deque(("reach", name, "") for name in roots)
    for _ in range(MAX_FEATURE_STEPS):
        if not queue:
            return state
        kind, name, value = queue.popleft()
        queue.extend(_step(state, members[name], kind, value))
    raise ValueError(f"feature activation exceeded {MAX_FEATURE_STEPS} steps")


def _static_row(workspace: Workspace, unified: _Activation, member: Member) -> dict[str, Any]:
    isolated = _activate(workspace, (member.name,))
    gaps: list[dict[str, Any]] = []
    for group in sorted(isolated.requests):
        own = isolated.requests[group]
        keys = sorted(dep.key for dep in member.deps
                      if (member.name, dep.key) in isolated.active and _group(dep, isolated) == group)
        for feature, sources in sorted(unified.requests[group].items()):
            if feature in own:
                continue
            gaps.append({"dependency": group[0], "kind": group[1], "feature": feature,
                         "enabled_by": sorted(sources), "flag": f"{keys[0]}/{feature}" if keys else None})
    candidates = sorted({gap["flag"] for gap in gaps if gap["flag"] is not None})
    return {"package": member.name, "manifest": member.manifest, "status": "exposed" if gaps else "isolated",
            "gaps": gaps, "candidate_features": candidates, "restoring_features": [], "probes": []}


def _run_probe(runner: Runner, budget: list[int], args: tuple[str, ...], probes: list[Any]) -> int | None:
    record: dict[str, Any] = {"args": list(args), "exit": None, "detail": "probe budget exhausted"}
    probes.append(record)
    if budget[0] <= 0:
        return None
    budget[0] -= 1
    try:
        code, detail = runner(args)
    except (OSError, subprocess.SubprocessError) as exc:
        record["detail"] = str(exc)[:MAX_DETAIL_CHARS]
        return None
    assert type(code) is int and isinstance(detail, str)
    record["exit"], record["detail"] = code, detail[-MAX_DETAIL_CHARS:]
    return code


def _probe_member(runner: Runner, budget: list[int], base: tuple[str, ...], row: dict[str, Any]) -> None:
    selected = (*base, "-p", row["package"])
    code = _run_probe(runner, budget, selected, row["probes"])
    if code is None or code == 0:
        row["status"] = "unknown" if code is None else "isolated_ok"
        return
    flags = row["candidate_features"][:MAX_CANDIDATES]
    trials = [(flag,) for flag in flags] + ([tuple(flags)] if len(flags) > 1 else [])
    for features in trials:
        code = _run_probe(runner, budget, (*selected, "--features", ",".join(features)), row["probes"])
        if code is None:
            row["status"] = "unknown"
            return
        if code == 0:
            row["status"], row["restoring_features"] = "feature_dependent", list(features)
            return
    row["status"] = "isolated_failure"


def build_report(root: Path, *, runner: Runner | None = None, packages: Sequence[str] = (),
                 max_probes: int = DEFAULT_MAX_PROBES, offline: bool = False) -> dict[str, Any]:
    assert isinstance(root, Path) and max_probes >= 1
    workspace = load_workspace(root)
    names = [member.name for member in workspace.members]
    missing = sorted(set(packages) - set(names))
    if missing:
        raise ValueError(f"unknown workspace package: {', '.join(missing)}")
    unified = _activate(workspace, names)
    rows = [_static_row(workspace, unified, member) for member in workspace.members
            if not packages or member.name in packages]
    probe: dict[str, Any] | None = None
    if runner is not None:
        budget, probes = [max_probes], []
        base = ("check", "--manifest-path", str(workspace.root / "Cargo.toml"), "--message-format", "short")
        base = (*base, "--offline") if offline else base
        probe = {"exit": _run_probe(runner, budget, (*base, "--workspace"), probes), "probes": probes}
        for row in rows:
            row["status"] = "unknown"
            if probe["exit"] == 0:
                _probe_member(runner, budget, base, row)
        assert 0 <= budget[0] <= max_probes
    counts: dict[str, int] = {}
    for row in rows:
        assert row["status"] in STATUSES, row
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    ok = all(row["status"] in OK_STATUSES for row in rows) and (probe is None or probe["exit"] == 0)
    return {"schema": SCHEMA, "root": str(workspace.root), "resolver": workspace.resolver,
            "mode": "static" if runner is None else "probe", "scope": "direct-dependencies",
            "workspace_probe": probe, "members": rows, "counts": dict(sorted(counts.items())), "ok": ok}


def format_text(report: dict[str, Any]) -> str:
    probe = report["workspace_probe"]
    lines = [f"cargo feature isolation root={report['root']} resolver={report['resolver']} "
             f"mode={report['mode']} ok={report['ok']}"]
    if probe is not None:
        lines.append(f"workspace check exit={probe['exit']}")
    for row in report["members"]:
        restore = ",".join(row["restoring_features"]) or "none"
        candidates = ",".join(row["candidate_features"]) or "none"
        lines.append(f"{row['package']} status={row['status']} restore={restore} candidates={candidates}")
        lines.extend(f"  gap {gap['dependency']}/{gap['feature']} kind={gap['kind']} "
                     f"enabled_by={','.join(gap['enabled_by'])} flag={gap['flag'] or 'indirect'}"
                     for gap in row["gaps"])
    return "\n".join(lines)


def _positive_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.cargo_feature_isolation", description=(
        "Flag Cargo workspace packages that build only with features a sibling enables."))
    parser.add_argument("--root", type=Path, default=Path("."), help="workspace root (default: .)")
    parser.add_argument("--package", action="append", default=[], help="limit to this package")
    parser.add_argument("--probe", action="store_true", help="run cargo check to confirm findings")
    parser.add_argument("--cargo", default="cargo", help="cargo executable for --probe")
    parser.add_argument("--timeout", type=_positive_seconds, default=DEFAULT_TIMEOUT)
    parser.add_argument("--max-probes", type=int, default=DEFAULT_MAX_PROBES)
    parser.add_argument("--offline", action="store_true", help="pass --offline to cargo")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every package builds alone")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _cargo_runner(cargo: str, cwd: Path, timeout: float) -> Runner:
    def run(args: tuple[str, ...]) -> tuple[int, str]:
        done = subprocess.run((cargo, *args), cwd=cwd, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=timeout, check=False)
        return done.returncode, done.stderr
    return run


def _execute(args: argparse.Namespace, runner: Runner) -> int:
    report = build_report(args.root, runner=runner if args.probe else None, packages=args.package,
                          max_probes=args.max_probes, offline=args.offline)
    text = canon(report) if args.json else format_text(report)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.max_probes < 1:
        parser.error("--max-probes must be a positive integer")
    try:
        return _execute(args, _cargo_runner(args.cargo, args.root, args.timeout))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


DST_SCENARIO: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "app": (("features", ('default = ["fast"]', 'fast = ["rayon?/web_spin", "dep:rayon", "serde?/std"]')),
            ("dependencies", ('serde = { workspace = true }', 'tokio = "1"',
                              'rayon = { version = "1", optional = true }', 'core = { path = "../core" }'))),
    "core": (("dependencies", ('serde = { version = "1", default-features = false, features = ["alloc"] }',)),),
    "lone": (("features", ('default = ["tokio?/full"]',)), ("dependencies", ('tokio = { version = "1", optional = true }',)),
             ("target.'cfg(unix)'.build-dependencies", ('cc = "1"',))),
    "web": (("dependencies", ('serde = { workspace = true, features = ["derive"] }',
                              'tokio = { version = "1", features = ["rt"] }',
                              'rayon = { version = "1", features = ["web_spin"] }')),
            ("build-dependencies", ('cc = { version = "1", features = ["parallel"] }',))),
}
DST_NEEDS = {"app": {"tokio/rt"}, "core": {"serde/derive", "serde/std"}, "lone": {"never/met"}}


class _FakeCargo:
    def __init__(self, faults: dict[int, str]) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.faults = faults

    def __call__(self, args: tuple[str, ...]) -> tuple[int, str]:
        self.calls.append(args)
        fault = self.faults.get(len(self.calls))
        if fault in ("oserror", "timeout"):
            raise FileNotFoundError("no cargo") if fault == "oserror" else subprocess.TimeoutExpired("cargo", 1.0)
        if fault == "fail":
            return 101, "error: injected failure"
        if "--workspace" in args:
            return 0, ""
        package = args[args.index("-p") + 1]
        enabled = set(args[args.index("--features") + 1].split(",")) if "--features" in args else set()
        needs = DST_NEEDS.get(package, set())
        return (0, "") if needs <= enabled else (101, f"error[E0433]: {package} needs {sorted(needs)}")


def _dst_write(root: Path, rng: Random, resolver: str = "2") -> Path:
    names = sorted(DST_SCENARIO)
    rng.shuffle(names)
    members = ", ".join(f'"crates/{name}"' for name in names) if rng.random() < 0.5 else '"crates/*"'
    root.mkdir(parents=True)
    (root / "Cargo.toml").write_text(
        f'[workspace]\nresolver = "{resolver}"\nmembers = [{members}]\n\n[workspace.dependencies]\n'
        'serde = { version = "1", default-features = false }\n', encoding="utf-8")
    for name in names:
        lines = [f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"']
        for section, entries in DST_SCENARIO[name]:
            lines.append(f"[{section}]\n" + "\n".join(rng.sample(entries, len(entries))))
        (root / "crates" / name).mkdir(parents=True)
        (root / "crates" / name / "Cargo.toml").write_text("\n\n".join(lines) + "\n", encoding="utf-8")
    return root


def _dst_static(root: Path) -> dict[str, Any]:
    reports = [build_report(_dst_write(root / f"perm{seed}", Random(seed))) for seed in DST_SEEDS[:6]]
    stripped = {canon({k: v for k, v in report.items() if k != "root"}) for report in reports}
    assert len(stripped) == 1, "report depends on manifest order"
    rows = {row["package"]: row for row in reports[0]["members"]}
    assert rows["app"]["candidate_features"] == ["serde/derive", "tokio/rt"]
    assert [gap["enabled_by"] for gap in rows["app"]["gaps"]] == [["web"], ["web"]]
    assert rows["core"]["candidate_features"] == ["serde/derive", "serde/std"]
    assert rows["lone"]["gaps"] == [{"dependency": "cc", "kind": "build", "feature": "parallel",
                                     "enabled_by": ["web"], "flag": "cc/parallel"}]
    assert rows["web"]["candidate_features"] == ["serde/alloc", "serde/std"]
    assert all(gap["feature"] not in ("full", "web_spin") for row in rows.values() for gap in row["gaps"])
    assert reports[0]["counts"] == {"exposed": 4} and not reports[0]["ok"]
    legacy = build_report(_dst_write(root / "legacy", Random(99), resolver="1"))
    assert {gap["kind"] for row in legacy["members"] for gap in row["gaps"]} == {"normal"}
    return reports[0]


def _dst_probe(root: Path, baseline: dict[str, Any]) -> None:
    fake = _FakeCargo({})
    report = build_report(root, runner=fake)
    rows = {row["package"]: row for row in report["members"]}
    assert len(fake.calls) == 11 and report["workspace_probe"]["exit"] == 0 and not report["ok"]
    assert (rows["app"]["status"], rows["app"]["restoring_features"]) == ("feature_dependent", ["tokio/rt"])
    assert rows["core"]["restoring_features"] == ["serde/derive", "serde/std"]
    assert rows["lone"]["status"] == "isolated_failure" and rows["web"]["status"] == "isolated_ok"
    assert all("--manifest-path" in call and "--offline" not in call for call in fake.calls)
    capped = _FakeCargo({})
    limited = build_report(root, runner=capped, max_probes=5, offline=True)
    assert len(capped.calls) == 5 and all("--offline" in call for call in capped.calls)
    assert [row["status"] for row in limited["members"]] == ["feature_dependent", *["unknown"] * 3]
    assert limited["members"][1]["probes"][-1]["detail"] == "probe budget exhausted"
    broken = build_report(root, runner=_FakeCargo({1: "fail"}))
    assert broken["counts"] == {"unknown": 4} and not broken["ok"]
    for seed in DST_SEEDS:
        rng = Random(seed)
        faults = {rng.randint(1, 11): rng.choice(("oserror", "timeout", "fail"))}
        first, second = _FakeCargo(dict(faults)), _FakeCargo(dict(faults))
        report = build_report(root, runner=first)
        assert canon(report) == canon(build_report(root, runner=second)), seed
        assert len(first.calls) <= DEFAULT_MAX_PROBES and first.calls == second.calls
        assert not report["ok"] and sum(report["counts"].values()) == 4
        probes = [probe for row in report["members"] for probe in row["probes"]]
        probes += report["workspace_probe"]["probes"]
        assert len(probes) == len(first.calls), seed
        if set(faults.values()) & {"oserror", "timeout"}:
            assert any(probe["exit"] is None for probe in probes), seed
            assert "unknown" in report["counts"], seed
        for row, static in zip(report["members"], baseline["members"], strict=True):
            assert row["gaps"] == static["gaps"] and row["status"] in STATUSES


def _dst_cli(*argv: str, runner: Runner | None = None) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv) if runner is None else _execute(build_parser().parse_args(argv), runner)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_flags(root: Path, workspace: Path) -> None:
    code, text, error = _dst_cli("--help")
    assert code == 0 and "--max-probes" in text and not error
    code, text, error = _dst_cli("--root", str(workspace))
    assert code == 0 and not error and "app status=exposed" in text
    assert _dst_cli("--root", str(workspace), "--strict")[0] == 1
    target = root / "nested/out/report.json"
    code, text, error = _dst_cli("--root", str(workspace), "--json", "--out", str(target))
    assert code == 0 and not error and text == canon(json.loads(text)) + "\n"
    assert target.read_text(encoding="utf-8") == text
    code, text, _ = _dst_cli("--root", str(workspace), "--probe", "--strict", "--json", runner=_FakeCargo({}))
    assert code == 1 and json.loads(text)["counts"]["feature_dependent"] == 2
    code, text, _ = _dst_cli("--root", str(workspace), "--package", "web", "--probe", "--strict",
                             runner=_FakeCargo({}))
    assert code == 0 and "web status=isolated_ok" in text
    missing = str(root / "no-such-cargo")
    code, text, error = _dst_cli("--root", str(workspace), "--probe", "--cargo", missing, "--json")
    assert code == 0 and not error and json.loads(text)["counts"] == {"unknown": 4}
    for argv in (("--root", str(root / "absent")), ("--root", str(workspace), "--package", "ghost"),
                 ("--timeout", "0"), ("--timeout", "nan"), ("--max-probes", "0"), ("--max-probes", "x"),
                 ("--root", str(workspace), "--out", str(root))):
        code, text, error = _dst_cli(*argv)
        assert code == 2 and not text and "error:" in error, argv
    edits = (
        ("crates/web/Cargo.toml", "[dependencies]", "[dependencies\n"),
        ("crates/web/Cargo.toml", 'name = "web"', 'name = "app"'),
        ("crates/app/Cargo.toml", '"dep:rayon"', '"dep:ghost"'),
        ("crates/app/Cargo.toml", '"fast"]', '"turbo"]'),
        ("Cargo.toml", "[workspace.dependencies]", "[unused]"),
        ("Cargo.toml", "[workspace]", "[workspace_typo]"),
        ("crates/core/Cargo.toml", 'features = ["alloc"]', 'features = "alloc"'),
        ("crates/web/Cargo.toml", '"rt"] }', '"rt"], default-features = "no" }'),
    )
    for index, (relative, old, new) in enumerate(edits):
        path = _dst_write(root / f"fault{index}", Random(index)) / relative
        text = path.read_text(encoding="utf-8")
        assert old in text, (relative, old)
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        try:
            build_report(root / f"fault{index}")
        except ValueError:
            continue
        raise AssertionError(f"manifest fault {index} was accepted")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    baseline = _dst_static(root)
    workspace = root / "perm0"
    _dst_probe(workspace, baseline)
    _dst_flags(root, workspace)
    args = build_parser().parse_args(())
    assert args.root == Path(".") and args.package == [] and not (args.probe or args.strict or args.json)
    assert (args.max_probes, args.timeout, args.out) == (DEFAULT_MAX_PROBES, DEFAULT_TIMEOUT, None)


if __name__ == "__main__":
    raise SystemExit(main())
