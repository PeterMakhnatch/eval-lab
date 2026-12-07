from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stdout
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch
from urllib.parse import unquote

from .rt_common import canon

MAX_MANIFEST = 1 << 20
MAX_EXPORTS = 4096
MAX_PROBES = 64
MAX_DEPTH = 32
MODES = ("import", "require")
PROBE = """
import {createRequire, isBuiltin} from 'node:module';
import {writeFileSync} from 'node:fs';
const [name, mode, receipt] = process.argv.slice(1);
let error = null;
try {
    if (isBuiltin(name)) throw new Error('specifier resolves to a Node builtin');
    if (mode === 'import') await import(name);
    else createRequire(import.meta.url)(name);
} catch (e) {
    error = String(e?.code || e?.name || 'Error') + ': ' + String(e?.message ?? e).slice(0, 1000);
}
writeFileSync(receipt, JSON.stringify(error));
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.node_packed_exports",
        description="Load a trusted npm tarball from a clean consumer with Node import and require. "
        "Directories are packed first. npm runs offline without lifecycle scripts; build first "
        "and cache any dependencies. Loading a package executes its code, not in a sandbox.",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("archive", nargs="?", type=Path, help="npm tarball or built package directory")
    group.add_argument("--package", type=Path, help="npm tarball or built package directory")
    parser.add_argument("--subpath", action="append", metavar="./ENTRY",
                        help="concrete export to load (repeatable; default: all literal exports; "
                        "supply concrete examples for export patterns)")
    parser.add_argument("--strict", action="store_true", help="exit 1 if either loader fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _manifest(directory: Path) -> dict[str, Any]:
    with (directory / "package.json").open("rb") as stream:
        data = stream.read(MAX_MANIFEST + 1)
    if len(data) > MAX_MANIFEST:
        raise ValueError("package.json exceeds the size limit")
    manifest = json.loads(data)
    if not isinstance(manifest, dict):
        raise ValueError("package.json must be an object")
    return manifest


def _environment(consumer: Path) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(consumer.parent / "home")}


def _npm(consumer: Path, *args: str) -> None:
    env = _environment(consumer)
    env["NPM_CONFIG_CACHE"] = str(Path(os.environ.get("NPM_CONFIG_CACHE", Path.home() / ".npm")).resolve())
    with tempfile.TemporaryFile() as errors:
        result = subprocess.run(
            ["npm", "--offline", "--ignore-scripts", "--no-audit", "--no-fund", *args],
            env=env, cwd=consumer, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=errors, timeout=60, check=False,
        )
        if result.returncode:
            errors.seek(max(0, errors.tell() - 2048))
            raise ValueError(f"npm {args[0]} failed: {errors.read(2048).decode(errors='replace').strip()}")


def _install(package: Path, consumer: Path) -> Path:
    assert consumer.is_dir() and package.is_absolute()
    (consumer / "package.json").write_text('{"private":true}', encoding="utf-8")
    if package.is_dir():
        packed = consumer.parent / "packed"
        packed.mkdir()
        _npm(consumer, "pack", str(package), "--pack-destination", str(packed))
        archives = packed.glob("*.tgz")
        archive = next(archives, None)
        if archive is None or next(archives, None) is not None:
            raise ValueError("npm pack did not produce exactly one tarball")
    else:
        archive = package
    _npm(consumer, "install", "--no-package-lock", "--install-links", str(archive))
    deps = _manifest(consumer).get("dependencies")
    if not isinstance(deps, dict) or len(deps) != 1:
        raise ValueError("npm install did not record exactly one direct dependency")
    name = next(iter(deps))
    if not re.fullmatch(r"(?:@[^./\\\s][^/\\\s]*/)?[^./\\\s][^/\\\s]*", name):
        raise ValueError(f"invalid installed package name: {name!r}")
    installed = consumer / "node_modules" / name
    if installed.resolve() != installed or not installed.is_dir():
        raise ValueError("npm did not install a private copy of the packed package")
    return installed


def _probe(consumer: Path, specifier: str, mode: str) -> str | None:
    assert mode in MODES and specifier
    receipt = consumer.parent / "receipt.json"
    receipt.unlink(missing_ok=True)
    try:
        result = subprocess.run(
            ["node", "--no-global-search-paths", "--input-type=module", "-e", PROBE,
             "--", specifier, mode, str(receipt)], cwd=consumer, env=_environment(consumer),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
    except subprocess.TimeoutExpired:
        return "Node load timed out"
    if result.returncode or not receipt.is_file():
        return f"Node exited {result.returncode} without completing the load"
    with receipt.open("rb") as stream:
        error = json.loads(stream.read(16384))
    if error is not None and not isinstance(error, str):
        raise ValueError("invalid Node load receipt")
    return error.replace(str(consumer), "<consumer>") if error is not None else None


def _module_sync(consumer: Path) -> bool:
    result = subprocess.run(
        ["node", "-p", "process.features.require_module === true"], cwd=consumer,
        env=_environment(consumer), stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True,
    )
    return result.stdout.strip() == b"true"


def _entries(manifest: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    exports = manifest.get("exports")
    if exports is None:
        raise ValueError("package.json has no declared exports")
    if isinstance(exports, dict) and any(k.startswith(".") for k in exports):
        if len(exports) > MAX_EXPORTS or not all(k == "." or k.startswith("./") for k in exports):
            raise ValueError("invalid or oversized exports subpath map")
        return exports, False
    return {".": exports}, True


def _subpaths(entries: dict[str, Any], requested: Sequence[str]) -> list[str]:
    if not requested and any("*" in k and v is not None for k, v in entries.items()):
        raise ValueError("exports contains patterns: specify concrete --subpath values")
    paths = requested or [k for k, v in entries.items() if v is not None]
    if not 0 < len(paths) <= MAX_PROBES // 2:
        raise ValueError(f"select 1 to {MAX_PROBES // 2} concrete export subpaths")
    for key in paths:
        if key == ".":
            continue
        if not key.startswith("./") or "*" in key or len(key) > 1024 or "\0" in key:
            raise ValueError(f"expected a concrete ./subpath, got {key!r}")
    return sorted(set(paths))


def _entry(entries: dict[str, Any], subpath: str) -> tuple[str, str | None]:
    if subpath in entries:
        return subpath, None
    best = (0, 0)
    match = (subpath, None)
    for key in entries:
        prefix, star, suffix = key.partition("*")
        rank = (len(prefix), len(key))
        if not star or "*" in suffix or rank <= best or len(subpath) <= len(prefix) + len(suffix):
            continue
        if subpath.startswith(prefix) and subpath.endswith(suffix):
            best, match = rank, (key, subpath[len(prefix):len(subpath) - len(suffix)])
    if best == (0, 0):
        raise ValueError(f"no declared export matches {subpath!r}")
    return match


class Leaf(NamedTuple):
    state: str
    branch: str
    target: str | None


def _string_leaf(value: str, branch: str, capture: str | None) -> Leaf:
    target = value if capture is None else value.replace("*", capture)
    invalid = not value.startswith("./") or any(
        part in (".", "..", "node_modules") for part in unquote(value[2:]).lower().split("/")
    )
    return Leaf("invalid" if invalid else "target", branch, target)


def _leaf(value: Any, branch: str, capture: str | None, mode: str, sync: Callable[[], bool]) -> Leaf:
    nodes: list[tuple[Any, str, int]] = [(value, branch, 0)]
    children: dict[int, range] = {}
    result: dict[int, Leaf] = {}
    for i, (item, path, depth) in enumerate(nodes):
        if isinstance(item, str):
            result[i] = _string_leaf(item, path, capture)
            continue
        if not isinstance(item, (list, dict)):
            result[i] = Leaf("null" if item is None else "invalid", path, None)
            continue
        if depth >= MAX_DEPTH or len(item) > MAX_EXPORTS:
            raise ValueError("exports condition tree exceeds inspection limits")
        first = len(nodes)
        if isinstance(item, list):
            nodes.extend((v, f"{path}[{k}]", depth + 1) for k, v in enumerate(item))
        else:
            nodes.extend((v, f"{path}[{canon(k)}]", depth + 1) for k, v in item.items()
                         if k in ("default", "node", "node-addons", mode) or (k == "module-sync" and sync()))
        if len(nodes) > MAX_EXPORTS:
            raise ValueError("too many active export conditions")
        children[i] = range(first, len(nodes))
    for i in reversed(children):
        item, path, _ = nodes[i]
        array = isinstance(item, list)
        choice = Leaf("null" if array else "undefined", path, None)
        for child in children[i]:
            candidate = result[child]
            if candidate.state != "undefined":
                choice = candidate
                if not array or choice.state == "target":
                    break
        result[i] = choice
    return result[0]


def build_report(package: Path, subpaths: Sequence[str] = ()) -> dict[str, Any]:
    package = package.resolve(strict=True)
    if not package.is_file() and not package.is_dir():
        raise ValueError("expected an npm tarball or built package directory")
    checks = []
    with tempfile.TemporaryDirectory(prefix="rs-node-packed-") as temporary:
        consumer = Path(temporary).resolve() / "consumer"
        if consumer.is_relative_to(package) or any((p / "node_modules").exists() for p in consumer.parents):
            raise ValueError("set TMPDIR outside the package and any ancestor node_modules lookup")
        consumer.mkdir()
        (consumer.parent / "home").mkdir()
        installed = _install(package, consumer)
        manifest = _manifest(installed)
        name = manifest.get("name")
        if not isinstance(name, str) or name != installed.relative_to(consumer / "node_modules").as_posix():
            raise ValueError("packed manifest name differs from the installed package name")
        entries, shorthand = _entries(manifest)
        sync = cache(lambda: _module_sync(consumer))
        for subpath in _subpaths(entries, subpaths):
            key, capture = _entry(entries, subpath)
            branch = "exports" if shorthand else f"exports[{canon(key)}]"
            specifier = name if subpath == "." else name + subpath[1:]
            for mode in MODES:
                leaf = _leaf(entries[key], branch, capture, mode, sync)
                error = _probe(consumer, specifier, mode)
                checks.append({"subpath": subpath, "mode": mode, "branch": leaf.branch,
                               "target": leaf.target, "ok": error is None, "error": error})
    assert 0 < len(checks) <= MAX_PROBES
    return {"schema": 1, "package": name, "checks": checks, "ok": all(row["ok"] for row in checks)}


def _text(report: dict[str, Any]) -> str:
    lines = [f"Packed exports: {report['package']}"]
    for row in report["checks"]:
        status = "PASS" if row["ok"] else "FAIL"
        detail = f": {row['error']}" if row["error"] else ""
        lines.append(f"{status} {row['mode']} {row['subpath']} {row['branch']} -> {row['target']}{detail}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.package or args.archive, args.subpath or ())
        text = (canon(report) if args.json else _text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


_DST_NAME = "@scope/pkg"
_DST_EXPORTS = {
    ".": {"import": "./esm.mjs", "require": "./cjs.cjs"},
    "./sub": {"node": {"import": "./sub.mjs", "require": "./sub.cjs"}, "default": "./fallback.cjs"},
}
_DST_SPECS = {".": _DST_NAME, "./sub": _DST_NAME + "/sub"}
_DST_TARGETS = {
    (_DST_NAME, "import"): "./esm.mjs",
    (_DST_NAME, "require"): "./cjs.cjs",
    (_DST_NAME + "/sub", "import"): "./sub.mjs",
    (_DST_NAME + "/sub", "require"): "./sub.cjs",
}


class _DstHost:
    def __init__(self, failing: dict[tuple[str, str], str]) -> None:
        self.failing = failing
        self.calls: list[tuple[str, str]] = []
        self.consumers: list[Path] = []

    def install(self, package: Path, consumer: Path) -> Path:
        assert not consumer.is_relative_to(package) and consumer not in self.consumers
        assert not (consumer / "node_modules").exists()
        self.consumers.append(consumer)
        installed = consumer / "node_modules" / _DST_NAME
        installed.mkdir(parents=True)
        (installed / "package.json").write_text(json.dumps({"name": _DST_NAME, "exports": _DST_EXPORTS}))
        return installed

    def probe(self, consumer: Path, specifier: str, mode: str) -> str | None:
        assert consumer == self.consumers[-1] and (specifier, mode) in _DST_TARGETS
        self.calls.append((specifier, mode))
        return self.failing.get((specifier, mode))


def _dst_cli(args: list[str], expected: int) -> str:
    output = io.StringIO()
    with redirect_stdout(output), patch.object(sys, "stderr", io.StringIO()):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert code == expected, (args, code, output.getvalue())
    return output.getvalue()


def _dst_checks(report: dict[str, Any], failing: dict[tuple[str, str], str], subpaths: list[str]) -> None:
    pairs = [(_DST_SPECS[s], m) for s in subpaths for m in MODES]
    assert report["package"] == _DST_NAME and len(report["checks"]) == len(pairs)
    assert report["ok"] == (not any(pair in failing for pair in pairs))
    for row in report["checks"]:
        pair = (_DST_SPECS[row["subpath"]], row["mode"])
        assert pair in pairs and row["mode"] in row["branch"]
        assert ("node" in row["branch"]) == (row["subpath"] == "./sub")
        assert row["target"] == _DST_TARGETS[pair]
        assert row["ok"] == (pair not in failing) and row["error"] == failing.get(pair)


def _dst_run(base: Path, seed: int, faults: int) -> str:
    rng = random.Random(seed)
    package = base / "input"
    package.mkdir(parents=True)
    failing = {pair: f"injected {rng.getrandbits(32):08x}" for pair in rng.sample(list(_DST_TARGETS), faults)}
    host = _DstHost(failing)
    with patch.object(sys.modules[__name__], "_install", host.install), patch.object(
        sys.modules[__name__], "_probe", host.probe
    ):
        args = [str(package), "--json", "--strict"]
        stdout = _dst_cli(args, int(bool(failing)))
        assert sorted(host.calls) == sorted(_DST_TARGETS) and str(base) not in stdout
        report = json.loads(stdout)
        _dst_checks(report, failing, list(_DST_SPECS))
        assert stdout == canon(report) + "\n"
        out = base / "nested" / "report.json"
        assert _dst_cli(["--package", str(package), "--json", "--out", str(out)], 0) == stdout
        assert out.read_text(encoding="utf-8") == stdout
        text = _dst_cli([str(package)], 0)
        assert all(message in text for message in failing.values())
        host.calls.clear()
        sub_failed = any(spec.endswith("/sub") for spec, _ in failing)
        sub = json.loads(_dst_cli([*args, "--subpath", "./sub"], int(sub_failed)))
        assert sorted(host.calls) == sorted(pair for pair in _DST_TARGETS if pair[0].endswith("/sub"))
        _dst_checks(sub, failing, ["./sub"])
        assert _dst_cli([*args, "--subpath", ".", "--subpath", "./sub"], int(bool(failing))) == stdout
    assert all(not consumer.exists() for consumer in host.consumers)
    return stdout


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert "--subpath" in _dst_cli(["--help"], 0)
    _dst_cli([], 2)
    _dst_cli(["--bogus"], 2)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        for faults in (0, 1, 3):
            first = _dst_run(Path(temporary) / f"a{faults}", 1729 + faults, faults)
            second = _dst_run(Path(temporary) / f"b{faults}", 1729 + faults, faults)
            assert first == second


if __name__ == "__main__":
    raise SystemExit(main())
