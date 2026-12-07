from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_INPUT_BYTES = 8 << 20
MAX_DETAIL_CHARS = 400
MAX_DETAIL_LINES = 3
MAX_CANDIDATES = 2
MAX_ROLE_COMMANDS = 2 * MAX_CANDIDATES + 1
MAX_COMMANDS = 2 * MAX_ROLE_COMMANDS
MAX_EXTRA_ARGS = 32
PROBE_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 1800.0
DEFAULT_CONTROL = "stable"
COMMANDS = ("check", "build")
ROLES = ("control", "floor")
STATUSES = frozenset({"built", "failed", "unavailable", "unmeasured"})
MEASURED = frozenset({"floor_holds", "floor_failed", "control_failed", "undeclared", "unlocked"})
UNMEASURED = frozenset({"control_unavailable", "control_unmeasured", "floor_unavailable", "floor_unmeasured",
                        "inputs_changed"})
EXIT_FAILED, EXIT_UNMEASURED = 1, 3
FORCED_ENV = {"CARGO_NET_OFFLINE": "true", "CARGO_TERM_COLOR": "never", "RUSTUP_AUTO_INSTALL": "0"}
SCRUBBED_ENV = frozenset({"RUSTUP_TOOLCHAIN", "RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_RUSTC",
                          "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER"})
VERSION_RE = re.compile(r"\d{1,6}(?:\.\d{1,6}){0,2}")
TOOLCHAIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
TOOL_VERSION_RE = re.compile(r"(rustc|cargo) (\d{1,6}\.\d{1,6}\.\d{1,6}(?:-[0-9A-Za-z.]+)?)(?:\s|$)")
CAUSES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("toolchain_missing", "unavailable", ("error: toolchain '", "is not installed for the toolchain")),
    ("lock_format", "failed", ("does not understand this lock file", "lock file version")),
    ("lock_stale", "failed", ("--locked was passed",)),
    ("offline_miss", "unmeasured", ("--offline was specified", "offline mode (--offline)", "failed to download")),
    ("manifest_rejected", "failed", ("failed to parse manifest", "this version of Cargo is older")),
    ("dependency_rust_version", "failed",
     ("cannot be built because it requires rustc", "is not supported by the following package")),
    ("compile", "failed", ("error[E", "could not compile")),
)
Runner = Callable[[tuple[str, ...], float], tuple[int, str, str]]


def _read_bounded(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"{path} exceeds {MAX_INPUT_BYTES} bytes")
    return data


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(_read_bounded(path).decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _inputs(root: Path, manifest: Path) -> dict[str, str | None]:
    paths = sorted({root / "Cargo.lock", root / "Cargo.toml", manifest})
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(_read_bounded(path)).hexdigest() if path.is_file() else None
        for path in paths
    }


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.partition("-")[0].split("."))


def _declared(root_data: Mapping[str, Any], data: Mapping[str, Any], where: str) -> tuple[str | None, str | None]:
    workspace = root_data.get("workspace")
    shared = workspace.get("package") if isinstance(workspace, dict) else None
    inherited = shared.get("rust-version") if isinstance(shared, dict) else None
    package = data.get("package")
    name: str | None = None
    raw = inherited
    if package is None:
        if not isinstance(workspace, dict):
            raise ValueError(f"{where} has neither [package] nor [workspace]")
    else:
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str) or not name:
            raise ValueError(f"{where} has no package name")
        raw = package.get("rust-version")
        if isinstance(raw, dict):
            if raw != {"workspace": True} or inherited is None:
                raise ValueError(f"{where}: rust-version inherits a missing workspace.package.rust-version")
            raw = inherited
    if raw is None:
        return name, None
    if not isinstance(raw, str) or VERSION_RE.fullmatch(raw) is None:
        raise ValueError(f"{where}: rust-version must be a bare version such as 1.70, got {raw!r}")
    return name, raw


def _floor_candidates(declared: str, override: str | None) -> tuple[str, ...]:
    if override is not None:
        return (override,)
    parts = declared.split(".")
    padded = ".".join((*parts, "0", "0")[:3])
    return (padded, declared) if len(parts) == 2 else (padded,)


def _invoke(
    runner: Runner, args: tuple[str, ...], timeout: float, log: list[dict[str, Any]]
) -> tuple[int | None, str, str, str]:
    assert len(log) < MAX_ROLE_COMMANDS, "command bound exceeded"
    record: dict[str, Any] = {"args": list(args), "exit": None, "detail": ""}
    log.append(record)
    try:
        code, stdout, stderr = runner(args, timeout)
    except subprocess.TimeoutExpired:
        record["detail"] = f"timeout after {timeout:g}s"
        return None, "", record["detail"], "timeout"
    except (OSError, subprocess.SubprocessError) as exc:
        record["detail"] = str(exc)[:MAX_DETAIL_CHARS]
        return None, "", record["detail"], "launch_error"
    assert type(code) is int and isinstance(stdout, str) and isinstance(stderr, str)
    record["exit"], record["detail"] = code, stderr[-MAX_DETAIL_CHARS:]
    return code, stdout, stderr, ""


def _probe(runner: Runner, toolchain: str, log: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    versions: dict[str, str] = {}
    for tool in ("rustc", "cargo"):
        code, stdout, stderr, fault = _invoke(runner, ("run", toolchain, tool, "--version"), PROBE_TIMEOUT, log)
        if fault:
            return fault, versions
        if code != 0:
            return ("not_installed" if "is not installed" in stderr else "probe_failed"), versions
        match = TOOL_VERSION_RE.match(stdout)
        if match is None or match[1] != tool:
            return "version_unreadable", versions
        versions[tool] = match[2]
    return "", versions


def _version_fault(role: str, versions: Mapping[str, str], floor: tuple[int, ...]) -> str:
    rustc, _, prerelease = versions["rustc"].partition("-")
    if versions["cargo"].partition("-")[0] != rustc:
        return "version_mismatch"
    parts = _parts(rustc)
    if role == "floor":
        return "" if not prerelease and parts[: len(floor)] == floor else "version_mismatch"
    return "" if parts >= (*floor, 0, 0)[:3] else "below_floor"


def _classify(code: int | None, stderr: str, fault: str) -> tuple[str, str, str]:
    tail = stderr[-MAX_DETAIL_CHARS:]
    if fault:
        return "unmeasured", fault, tail
    assert type(code) is int
    if code == 0:
        return "built", "", ""
    if code < 0:
        return "unmeasured", "signal", tail
    for reason, status, needles in CAUSES:
        for needle in needles:
            at = stderr.find(needle)
            if at >= 0:
                end = stderr.find("\n", at)
                line = stderr[stderr.rfind("\n", 0, at) + 1: len(stderr) if end < 0 else end]
                return status, reason, line.strip()[:MAX_DETAIL_CHARS]
    return "failed", "other", tail


def _check_toolchain(
    runner: Runner, role: str, candidates: tuple[str, ...], floor: tuple[int, ...],
    build_args: tuple[str, ...], timeout: float,
) -> dict[str, Any]:
    assert role in ROLES and 0 < len(candidates) <= MAX_CANDIDATES
    log: list[dict[str, Any]] = []
    row: dict[str, Any] = {
        "role": role, "candidates": list(candidates), "toolchain": None, "rustc": None, "cargo": None,
        "status": "unavailable", "reason": "", "exit": None, "detail": "", "commands": log,
    }
    for toolchain in candidates:
        reason, versions = _probe(runner, toolchain, log)
        reason = reason or _version_fault(role, versions, floor)
        row.update(reason=reason, rustc=versions.get("rustc"), cargo=versions.get("cargo"),
                   detail=log[-1]["detail"])
        if not reason:
            row["toolchain"] = toolchain
            break
    if row["toolchain"] is None:
        return row
    code, _, stderr, fault = _invoke(runner, ("run", row["toolchain"], "cargo", *build_args), timeout, log)
    status, reason, detail = _classify(code, stderr, fault)
    row.update(status=status, reason=reason, exit=code, detail=detail)
    assert status in STATUSES and (status == "built") == (code == 0)
    return row


def _verdict(rows: Sequence[Mapping[str, Any]]) -> str:
    assert [row["role"] for row in rows] == list(ROLES)
    for row in rows:
        if row["status"] != "built":
            return f"{row['role']}_{row['status']}"
    return "floor_holds"


def build_report(
    root: Path, runner: Runner, target_root: Path, *, manifest_path: Path | None = None,
    control: str = DEFAULT_CONTROL, floor_toolchain: str | None = None, command: str = "check",
    cargo_args: Sequence[str] = (), timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    assert isinstance(root, Path) and isinstance(target_root, Path)
    assert math.isfinite(timeout) and timeout > 0
    if command not in COMMANDS or len(cargo_args) > MAX_EXTRA_ARGS:
        raise ValueError(f"expected a command in {COMMANDS} and at most {MAX_EXTRA_ARGS} extra cargo arguments")
    for name in (control, floor_toolchain):
        if name is not None and TOOLCHAIN_RE.fullmatch(name) is None:
            raise ValueError(f"invalid toolchain name: {name!r}")
    relative = Path("Cargo.toml") if manifest_path is None else manifest_path
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("--manifest-path must be relative to --root and stay inside it")
    root = root.resolve()
    manifest = root / relative
    root_data = _load_toml(root / "Cargo.toml")
    data = root_data if manifest == root / "Cargo.toml" else _load_toml(manifest)
    package, declared = _declared(root_data, data, str(manifest))
    shared = (command, "--locked", "--offline", "--manifest-path", str(manifest), *cargo_args)
    before = _inputs(root, manifest)
    rows: list[dict[str, Any]] = []
    if declared is None:
        verdict = "undeclared"
    elif before["Cargo.lock"] is None:
        verdict = "unlocked"
    else:
        floor = _parts(declared)
        plan = ((ROLES[0], (control,)), (ROLES[1], _floor_candidates(declared, floor_toolchain)))
        rows = [
            _check_toolchain(runner, role, candidates, floor,
                             (*shared, "--target-dir", str(target_root / role)), timeout)
            for role, candidates in plan
        ]
        verdict = _verdict(rows) if _inputs(root, manifest) == before else "inputs_changed"
    assert verdict in MEASURED | UNMEASURED, verdict
    assert sum(len(row["commands"]) for row in rows) <= MAX_COMMANDS
    return {
        "schema": SCHEMA, "root": str(root), "manifest": relative.as_posix(), "package": package,
        "rust_version": declared, "cargo_args": list(shared), "inputs": before, "toolchains": rows,
        "verdict": verdict, "measured": verdict in MEASURED, "ok": verdict == "floor_holds",
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"cargo rust-version floor root={report['root']} manifest={report['manifest']} "
             f"package={report['package'] or 'none'} rust_version={report['rust_version'] or 'none'} "
             f"verdict={report['verdict']} measured={report['measured']} ok={report['ok']}"]
    for row in report["toolchains"]:
        lines.append(f"{row['role']} toolchain={row['toolchain'] or '|'.join(row['candidates'])} "
                     f"rustc={row['rustc'] or 'none'} status={row['status']} "
                     f"reason={row['reason'] or 'none'} exit={row['exit']}")
        lines.extend(f"  {line}" for line in row["detail"].splitlines()[-MAX_DETAIL_LINES:])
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
    parser = argparse.ArgumentParser(prog="python -m repo_suites.cargo_rust_version_floor", description=(
        "Build one locked crate offline with its declared rust-version toolchain and a current control; "
        "with --strict exit 1 on a measured failure and 3 when a toolchain or build is unmeasured."))
    parser.add_argument("--root", type=Path, default=Path("."), help="directory holding Cargo.lock (default: .)")
    parser.add_argument("--manifest-path", type=Path, help="member manifest relative to --root")
    parser.add_argument("--control", default=DEFAULT_CONTROL, help="current control toolchain (default: stable)")
    parser.add_argument("--floor-toolchain", help="toolchain name for the declared rust-version")
    parser.add_argument("--rustup", default="rustup", help="rustup executable")
    parser.add_argument("--command", choices=COMMANDS, default="check", help="cargo subcommand")
    parser.add_argument("--cargo-arg", action="append", default=[], help="extra build argument, as --cargo-arg=--all-features")
    parser.add_argument("--target-dir", type=Path, help="keep build output here (default: temporary)")
    parser.add_argument("--timeout", type=_positive_seconds, default=DEFAULT_TIMEOUT, help="seconds per build")
    parser.add_argument("--strict", action="store_true", help="exit 1 on failure, 3 when unmeasured")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _offline_env(base: Mapping[str, str]) -> dict[str, str]:
    return {**{key: value for key, value in base.items() if key not in SCRUBBED_ENV}, **FORCED_ENV}


def _rustup_runner(rustup: str, cwd: Path, env: Mapping[str, str]) -> Runner:
    def run(args: tuple[str, ...], timeout: float) -> tuple[int, str, str]:
        done = subprocess.run((rustup, *args), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=timeout, check=False)
        return done.returncode, done.stdout, done.stderr
    return run


def _execute(args: argparse.Namespace, runner: Runner, target_root: Path) -> int:
    report = build_report(args.root, runner, target_root, manifest_path=args.manifest_path, control=args.control,
                          floor_toolchain=args.floor_toolchain, command=args.command, cargo_args=args.cargo_arg,
                          timeout=args.timeout)
    text = canon(report) if args.json else format_text(report)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    if not args.strict or report["ok"]:
        return 0
    return EXIT_FAILED if report["measured"] else EXIT_UNMEASURED


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        runner = _rustup_runner(args.rustup, args.root, _offline_env(os.environ))
        if args.target_dir is not None:
            return _execute(args, runner, args.target_dir.resolve())
        with tempfile.TemporaryDirectory(prefix="repo-suites-rust-floor-") as temporary:
            return _execute(args, runner, Path(temporary))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


DST_SEEDS = tuple(range(24))
DST_LOCK = 'version = 3\n\n[[package]]\nname = "demo"\nversion = "0.1.0"\n'
DST_BOTH = {"stable": "1.84.0", "1.70.0": "1.70.0"}
DST_POOL = (("stable", "1.84.0"), ("1.70.0", "1.70.0"), ("1.70", "1.70.3"), ("1.64.0", "1.64.0"))
DST_FAULTS = ("oserror", "timeout", "signal", "mutate")
DST_STATUS = {"toolchain_missing": "unavailable", "offline_miss": "unmeasured"}
DST_STDERR = {
    "toolchain_missing": "error: 'cargo' is not installed for the toolchain '1.70.0-x86_64-unknown-linux-gnu'\n",
    "lock_format": "error: failed to parse lock file\n\nCaused by:\n  lock file version `4` was found, but this "
                   "version of Cargo does not understand this lock file\n",
    "lock_stale": "error: the lock file /w/Cargo.lock needs to be updated but --locked was passed to prevent this\n"
                  "remove the --locked flag and use --offline instead.\n",
    "offline_miss": "error: failed to download `dep v1.2.0`\n\nCaused by:\n  HTTP request, but --offline was specified\n",
    "manifest_rejected": "error: failed to parse manifest at `/w/Cargo.toml`\n\nCaused by:\n  feature `x` is required\n",
    "dependency_rust_version": "warning: unused\nerror: package `dep v1.2.0` cannot be built because it requires "
                               "rustc 1.75 or newer\nEither upgrade to rustc 1.75 or newer, or use cargo update\n",
    "compile": "error[E0658]: use of unstable library feature\nerror: could not compile `demo` (lib)\n",
    "other": "error: unexpected argument '--locked' found\n",
}
DST_SCRIPT = """#!/bin/sh
[ "$1" = run ] || exit 2
case "$2" in
  stable) version=1.84.0 ;;
  1.70.0) version=1.70.0 ;;
  *) echo "error: toolchain '$2-x86_64-unknown-linux-gnu' is not installed" >&2; exit 1 ;;
esac
if [ "$4" = --version ]; then echo "$3 $version (0123abcde 2024-01-01)"; exit 0; fi
[ "$CARGO_NET_OFFLINE" = true ] && [ -z "$RUSTC" ] && [ -f Cargo.lock ] || exit 9
if [ "$version" = 1.70.0 ] && [ -e "$0.fail" ]; then
  echo "error: package \\`dep v1.2.0\\` cannot be built because it requires rustc 1.75 or newer" >&2; exit 101
fi
exit 0
"""


class _FakeRustup:
    def __init__(self, installed: Mapping[str, str], needs: tuple[int, ...], cause: str,
                 faults: Mapping[int, str], lock: Path) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.installed, self.needs, self.cause, self.faults, self.lock = installed, needs, cause, faults, lock

    def __call__(self, args: tuple[str, ...], timeout: float) -> tuple[int, str, str]:
        self.calls.append(args)
        assert args[0] == "run" and timeout > 0
        fault = self.faults.get(len(self.calls))
        if fault == "oserror":
            raise FileNotFoundError("no rustup")
        if fault == "timeout":
            raise subprocess.TimeoutExpired("rustup", timeout)
        if fault == "signal":
            return -9, "", ""
        if fault == "mutate":
            self.lock.write_bytes(self.lock.read_bytes() + b"\n")
        version = self.installed.get(args[1])
        if version is None:
            return 1, "", f"error: toolchain '{args[1]}-x86_64-unknown-linux-gnu' is not installed\n"
        if args[3:] == ("--version",):
            return 0, f"{args[2]} {version} (0123abcde 2024-01-01)\n", ""
        assert args[2] == "cargo" and timeout != PROBE_TIMEOUT
        return (0, "", "    Finished dev profile\n") if _parts(version) >= self.needs else (101, "", DST_STDERR[self.cause])


def _dst_crate(crate: Path, rust_version: str | None = '"1.70"', lock: bool = True) -> Path:
    crate.mkdir(parents=True)
    declared = "" if rust_version is None else f"rust-version = {rust_version}\n"
    (crate / "Cargo.toml").write_text(
        f'[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n{declared}', encoding="utf-8")
    if lock:
        (crate / "Cargo.lock").write_text(DST_LOCK, encoding="utf-8")
    return crate


def _dst_invariants(report: Mapping[str, Any], fake: _FakeRustup) -> None:
    rows = report["toolchains"]
    commands = [command for row in rows for command in row["commands"]]
    assert [tuple(command["args"]) for command in commands] == fake.calls and len(commands) <= MAX_COMMANDS
    builds = [call for call in fake.calls if call[3] != "--version"]
    assert len(builds) <= len(ROLES) and len({call[-1] for call in builds}) == len(builds)
    for call in builds:
        assert call[2] == "cargo" and call[3:-2] == tuple(report["cargo_args"]) and call[-2] == "--target-dir"
        assert call[4:6] == ("--locked", "--offline")
    for row in rows:
        assert row["status"] in STATUSES and (row["status"] == "built") == (row["exit"] == 0)
        assert (row["toolchain"] is None) <= (row["status"] == "unavailable" and row["exit"] is None)
    verdict = report["verdict"]
    assert report["measured"] == (verdict in MEASURED) and report["ok"] == (verdict == "floor_holds")
    if verdict == "floor_holds":
        assert [row["status"] for row in rows] == ["built", "built"]
    if verdict == "floor_failed":
        assert rows[0]["status"] == "built" and rows[1]["status"] == "failed" and rows[1]["exit"] > 0
        assert rows[1]["reason"] not in DST_STATUS and _parts(rows[1]["rustc"]) <= _parts(rows[0]["rustc"])


def _dst_run(crate: Path, installed: Mapping[str, str], needs: tuple[int, ...] = (1, 0), cause: str = "compile",
             faults: Mapping[int, str] | None = None, **options: Any) -> tuple[dict[str, Any], _FakeRustup]:
    crate = crate.resolve()
    fake = _FakeRustup(installed, needs, cause, faults or {}, crate / "Cargo.lock")
    report = build_report(crate, fake, crate / "dst-target", **options)
    _dst_invariants(report, fake)
    return report, fake


def _dst_matrix(root: Path) -> None:
    crate = _dst_crate(root / "crate")
    report, fake = _dst_run(crate, DST_BOTH, (1, 70))
    control, floor = report["toolchains"]
    assert (report["verdict"], report["rust_version"], report["package"]) == ("floor_holds", "1.70", "demo")
    assert [call[1:3] for call in fake.calls] == [(name, tool) for name in ("stable", "1.70.0")
                                                  for tool in ("rustc", "cargo", "cargo")]
    assert (control["rustc"], floor["rustc"], floor["candidates"]) == ("1.84.0", "1.70.0", ["1.70.0", "1.70"])
    assert set(report["inputs"]) == {"Cargo.lock", "Cargo.toml"} and all(report["inputs"].values())
    report, fake = _dst_run(crate, {"stable": "1.84.0", "1.70": "1.70.3"})
    assert report["verdict"] == "floor_holds" and len(fake.calls) == 7
    assert (report["toolchains"][1]["toolchain"], report["toolchains"][1]["rustc"]) == ("1.70", "1.70.3")
    for cause in sorted(DST_STDERR):
        report, fake = _dst_run(crate, DST_BOTH, (1, 75), cause)
        floor, status = report["toolchains"][1], DST_STATUS.get(cause, "failed")
        assert (report["verdict"], floor["reason"], floor["exit"]) == (f"floor_{status}", cause, 101), cause
        assert report["measured"] == (status == "failed") and "\n" not in floor["detail"].strip()
        assert floor["detail"] and floor["detail"] in DST_STDERR[cause], cause
        assert _dst_run(crate, DST_BOTH, (1, 99), cause)[0]["verdict"] == f"control_{status}", cause
    cases: tuple[tuple[dict[str, str], str, int, str, int], ...] = (
        ({"stable": "1.84.0"}, "floor_unavailable", 1, "not_installed", 5),
        ({"1.70.0": "1.70.0"}, "control_unavailable", 0, "not_installed", 4),
        ({"stable": "1.60.0", "1.70.0": "1.70.0"}, "control_unavailable", 0, "below_floor", 5),
        ({"stable": "1.84.0", "1.70.0": "1.71.0"}, "floor_unavailable", 1, "not_installed", 6),
        ({"stable": "1.84.0", "1.70.0": "1.70.0-nightly", "1.70": "1.71.0"}, "floor_unavailable", 1,
         "version_mismatch", 7),
    )
    for installed, verdict, index, reason, calls in cases:
        report, fake = _dst_run(crate, installed)
        row = report["toolchains"][index]
        assert (report["verdict"], row["reason"], len(fake.calls)) == (verdict, reason, calls), installed
        assert not report["measured"] and row["toolchain"] is None and row["exit"] is None
    report, fake = _dst_run(crate, DST_BOTH, floor_toolchain="stable", command="build", cargo_args=("--all-features",))
    assert report["toolchains"][1]["reason"] == "version_mismatch" and len(fake.calls) == 5
    assert fake.calls[2][3] == "build" and fake.calls[2][-3] == "--all-features"
    for name, version, lock, verdict in (("bare", None, True, "undeclared"), ("nolock", '"1.70"', False, "unlocked")):
        report, fake = _dst_run(_dst_crate(root / name, version, lock), DST_BOTH)
        assert (report["verdict"], report["measured"], report["ok"]) == (verdict, True, False)
        assert not fake.calls and not report["toolchains"]


def _dst_workspace(root: Path) -> None:
    _dst_crate(root / "crates" / "demo", "{ workspace = true }", lock=False)
    (root / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/demo"]\n\n[workspace.package]\nrust-version = "1.70.0"\n', encoding="utf-8")
    (root / "Cargo.lock").write_text(DST_LOCK, encoding="utf-8")
    member = Path("crates/demo/Cargo.toml")
    report, fake = _dst_run(root, DST_BOTH, (1, 75), "lock_format", manifest_path=member)
    assert (report["verdict"], report["package"], report["rust_version"]) == ("floor_failed", "demo", "1.70.0")
    assert report["toolchains"][1]["candidates"] == ["1.70.0"] and len(report["inputs"]) == 3
    assert fake.calls[-1][7] == str(root.resolve() / member) and report["manifest"] == member.as_posix()
    virtual, _ = _dst_run(root, DST_BOTH)
    assert (virtual["verdict"], virtual["package"], virtual["rust_version"]) == ("floor_holds", None, "1.70.0")
    report, _ = _dst_run(root, DST_BOTH, faults={6: "mutate"}, manifest_path=member)
    assert (report["verdict"], report["measured"]) == ("inputs_changed", False)
    assert [row["status"] for row in report["toolchains"]] == ["built", "built"]


def _dst_faults(root: Path) -> None:
    reasons = {"oserror": "launch_error", "timeout": "timeout", "signal": "signal"}
    for seed in DST_SEEDS:
        replays: list[str] = []
        for attempt in range(2):
            rng = Random(seed)
            crate = _dst_crate(root / f"seed{seed}-{attempt}", rng.choice(('"1.70"', '"1.70.0"', '"1.64"')))
            installed = {name: version for name, version in DST_POOL if rng.random() < 0.8}
            at, fault = rng.randint(1, 7), rng.choice(DST_FAULTS)
            needs, cause = rng.choice(((1, 0), (1, 75), (1, 99))), rng.choice(sorted(DST_STDERR))
            report, fake = _dst_run(crate, installed, needs, cause, {at: fault})
            replays.append(canon(report).replace(str(crate.resolve()), "<crate>"))
            if at > len(fake.calls):
                continue
            if fault == "mutate":
                assert report["verdict"] == "inputs_changed" and not report["measured"], seed
                continue
            record = [command for row in report["toolchains"] for command in row["commands"]][at - 1]
            owner = next(row for row in report["toolchains"] if any(item is record for item in row["commands"]))
            if fake.calls[at - 1][3] != "--version":
                assert (owner["status"], owner["reason"]) == ("unmeasured", reasons[fault]), seed
                assert report["verdict"] != f"{owner['role']}_failed" and not report["ok"], seed
            elif owner["toolchain"] is None:
                assert owner["status"] == "unavailable" and owner["exit"] is None, seed
        assert replays[0] == replays[1], seed


def _dst_cli(*argv: str, runner: Runner | None = None, target: Path | None = None) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr), patch.dict(os.environ, {"RUSTC": "/absent/rustc"}):
        try:
            code = (main(argv) if runner is None or target is None
                    else _execute(build_parser().parse_args(argv), runner, target))
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_flags(root: Path, crate: Path) -> None:
    code, text, error = _dst_cli("--help")
    assert code == 0 and "--floor-toolchain" in text and "--strict" in text and not error
    script, missing = root / "fake-rustup", str(root / "no-such-rustup")
    script.write_text(DST_SCRIPT, encoding="utf-8")
    script.chmod(0o755)
    base = ("--root", str(crate), "--rustup", str(script))
    code, text, error = _dst_cli(*base, "--strict")
    assert code == 0 and not error and "verdict=floor_holds measured=True ok=True" in text, text
    assert not (crate / "target").exists()
    Path(f"{script}.fail").write_text("", encoding="utf-8")
    target = root / "nested" / "out" / "report.json"
    code, text, error = _dst_cli(*base, "--strict", "--json", "--out", str(target))
    report = json.loads(text)
    assert code == EXIT_FAILED and not error and text == canon(report) + "\n" == target.read_text(encoding="utf-8")
    assert (report["verdict"], report["toolchains"][1]["reason"]) == ("floor_failed", "dependency_rust_version")
    code, text, _ = _dst_cli(*base)
    assert code == 0 and "floor toolchain=1.70.0 rustc=1.70.0 status=failed" in text and "requires rustc 1.75" in text
    code, text, error = _dst_cli(*base, "--strict", "--json", "--control", "beta")
    assert code == EXIT_UNMEASURED and json.loads(text)["verdict"] == "control_unavailable"
    code, text, error = _dst_cli("--root", str(crate), "--rustup", missing, "--strict", "--json")
    rows = json.loads(text)["toolchains"]
    assert code == EXIT_UNMEASURED and not error and {row["reason"] for row in rows} == {"launch_error"}
    assert _dst_cli("--root", str(crate), "--rustup", missing)[0] == 0
    fake = _FakeRustup(DST_BOTH, (1, 0), "compile", {}, crate / "Cargo.lock")
    kept = root / "kept"
    code, _, _ = _dst_cli("--root", str(crate), "--cargo-arg=--all-features", "--command", "build", "--strict",
                          "--timeout", "5", runner=fake, target=kept)
    assert code == 0 and [call[-1] for call in fake.calls if call[3] == "build"] == [str(kept / role) for role in ROLES]
    usage: tuple[tuple[str, ...], ...] = (
        ("--root", str(root / "absent")), ("--root", str(crate), "--manifest-path", "../crate/Cargo.toml"),
        ("--root", str(crate), "--control=-x"), ("--root", str(crate), "--floor-toolchain", "a b"),
        ("--timeout", "0"), ("--timeout", "nan"), ("--command", "test"), ("--root", str(crate), "--out", str(root)),
        *(("--root", str(_dst_crate(root / f"usage{index}", value)))
          for index, value in enumerate(('">=1.70"', "170", "{ workspace = true }", '"1.70.0-beta"'))),
    )
    for argv in usage:
        code, text, error = _dst_cli(*argv, "--rustup", missing)
        assert code == 2 and not text and "error:" in error, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_matrix(root)
    _dst_workspace(root / "workspace")
    _dst_faults(root)
    _dst_flags(root, root / "crate")
    assert _offline_env({"PATH": "/bin", "RUSTC": "x", "CARGO_NET_OFFLINE": "false"}) == {"PATH": "/bin", **FORCED_ENV}
    args = build_parser().parse_args(())
    assert (args.root, args.control, args.command, args.rustup) == (Path("."), DEFAULT_CONTROL, "check", "rustup")
    assert (args.manifest_path, args.floor_toolchain, args.target_dir, args.out) == (None, None, None, None)
    assert args.cargo_arg == [] and args.timeout == DEFAULT_TIMEOUT and not (args.strict or args.json)


if __name__ == "__main__":
    raise SystemExit(main())
