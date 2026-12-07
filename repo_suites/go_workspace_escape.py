from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Any
from unittest.mock import patch

from .rt_common import canon

MAX_MODULES = 64
MAX_OUTPUT = 16 << 20
MAX_RECORDS = 100_000
MAX_REQUIRES = 4096
PACKAGE_LIST = ("list", "-deps", "-e", "-test", "-json=ImportPath,Dir,Module,Error,Standard", "./...")
type Rows = list[dict[str, Any]]


def _go(cwd: Path, work: str | None, args: tuple[str, ...]) -> str:
    env = os.environ | {"GOTOOLCHAIN": "local", "GOPROXY": "off", "GONOPROXY": "none",
                        "GOSUMDB": "off", "GOVCS": "*:off"}
    if work is not None:
        env["GOWORK"] = work
    with TemporaryFile() as output, TemporaryFile() as errors:
        proc = subprocess.run(("go", *args), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=output, stderr=errors, timeout=30, check=False)
        if proc.returncode:
            errors.seek(0)
            message = errors.read(2000).decode("utf-8", errors="replace").strip()
            raise ValueError(f"go {args[0]} in {cwd} exited {proc.returncode}: {message}")
        if output.tell() > MAX_OUTPUT:
            raise ValueError(f"go {args[0]} output exceeds {MAX_OUTPUT} bytes")
        output.seek(0)
        return output.read(MAX_OUTPUT).decode("utf-8")


def _records(raw: str) -> list[dict[str, Any]]:
    if len(raw) > MAX_OUTPUT:
        raise ValueError("Go JSON stream exceeds the output limit")
    decoder = json.JSONDecoder()
    records: list[dict[str, Any]] = []
    pos = 0
    while pos < len(raw):
        if raw[pos] in " \t\r\n":
            pos += 1
            continue
        if len(records) == MAX_RECORDS:
            raise ValueError("Go JSON stream exceeds the record limit")
        value, pos = decoder.raw_decode(raw, pos)
        if not isinstance(value, dict):
            raise ValueError("expected a Go JSON object")
        records.append(value)
    return records


def _text(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"missing Go field: {key}")
    return value


def _absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"expected an absolute Go path: {value}")
    return path


def _members(checkout: Path, selected: Path | None, work: str) -> dict[str, Path]:
    rows = _records(_go(selected or checkout, work, ("list", "-m", "-json")))
    members: dict[str, Path] = {}
    for row in rows:
        if row.get("Main") is not True or row.get("Error"):
            raise ValueError("expected main modules from the active workspace")
        path = _absolute(_text(row, "Dir")).resolve()
        if path.is_relative_to(checkout) and (selected is None or selected == path):
            name = _text(row, "Path")
            if name in members or len(members) == MAX_MODULES:
                raise ValueError("duplicate or too many selected workspace modules")
            members[name] = path
    if not members:
        raise ValueError(f"no active workspace module selected in {selected or checkout}")
    return members


@dataclass(frozen=True)
class _Origin:
    kind: str
    directory: Path | None
    version: str

    def external_local(self, checkout: Path) -> bool:
        return (self.kind in ("main", "local-replace") and self.directory is not None
                and not self.directory.is_relative_to(checkout))


@dataclass
class _View:
    origins: dict[str, _Origin] = field(default_factory=dict)
    imports: dict[str, set[str]] = field(default_factory=dict)
    unresolved: dict[str, str] = field(default_factory=dict)


def _package_root(module: dict[str, Any], package: str, directory: Path) -> Path:
    if module.get("Dir"):
        root = _absolute(_text(module, "Dir"))
        if directory.is_relative_to(root):
            return root
    name = _text(module, "Path")
    if package == name:
        return directory
    if package.startswith(name + "/"):
        suffix = Path(package[len(name) + 1:]).parts
        if suffix and directory.parts[-len(suffix):] == suffix:
            return directory.parents[len(suffix) - 1]
    raise ValueError(f"package directory does not match import path: {package}")


def _origin(module: dict[str, Any], root: Path | None) -> _Origin:
    name = _text(module, "Path")
    replacement = module.get("Replace")
    if replacement is not None and not isinstance(replacement, dict):
        raise ValueError(f"invalid replacement for {name}")
    source = replacement if replacement is not None else module
    if module.get("Main") is True:
        kind = "main"
    elif replacement is not None and not source.get("Version"):
        _text(replacement, "Path")
        kind = "local-replace"
    else:
        kind = "versioned"
    if kind != "versioned" and root is None:
        raise ValueError(f"Go did not report the local source directory for {name}")
    return _Origin(kind, root.resolve() if root else None,
                   _text(source, "Version") if kind == "versioned" else "")


def _view(directory: Path, work: str) -> _View:
    view = _View()
    for row in _records(_go(directory, work, PACKAGE_LIST)):
        package = _text(row, "ImportPath")
        error = row.get("Error")
        if isinstance(error, dict):
            message = _text(error, "Err")
            if work != "off" or row.get("Dir") or package == "./...":
                raise ValueError(f"{directory} ({work}): {package}: {message}")
            view.unresolved[package] = message
            continue
        if error is not None:
            raise ValueError(f"invalid package error: {package}")
        if row.get("Standard") is True:
            continue
        module = row.get("Module")
        if not isinstance(module, dict):
            raise ValueError(f"missing module metadata: {package}")
        name = _text(module, "Path")
        origin = _origin(module, _package_root(module, package, _absolute(_text(row, "Dir"))))
        if view.origins.setdefault(name, origin) != origin:
            raise ValueError(f"conflicting module origins: {name}")
        view.imports.setdefault(name, set()).add(package)
    return view


def _requires(directory: Path, work: str) -> set[str]:
    records = _records(_go(directory, work, ("mod", "edit", "-json")))
    if len(records) != 1:
        raise ValueError(f"expected one go.mod in {directory}")
    requirements = records[0].get("Require")
    if requirements is None:
        return set()
    if not isinstance(requirements, list) or len(requirements) > MAX_REQUIRES:
        raise ValueError(f"invalid or oversized go.mod requirement list in {directory}")
    names: set[str] = set()
    for requirement in requirements:
        if not isinstance(requirement, dict):
            raise ValueError(f"invalid go.mod requirement in {directory}")
        names.add(_text(requirement, "Path"))
    return names


def _add_declared(view: _View, directory: Path, work: str, required: set[str]) -> None:
    missing = sorted(required - view.origins.keys())
    for start in range(0, len(missing), 64):
        batch = missing[start:start + 64]
        args = ("list", "-m", "-e", "-json", "--", *batch)
        pending = set(batch)
        for module in _records(_go(directory, work, args)):
            name = _text(module, "Path")
            if name not in pending:
                raise ValueError(f"unexpected module from go list: {name}")
            pending.remove(name)
            error = module.get("Error")
            if isinstance(error, dict) and work == "off":
                view.unresolved[name] = _text(error, "Err")
                continue
            if error is not None:
                raise ValueError(f"cannot resolve declared module {name}: {error}")
            root = _absolute(_text(module, "Dir")) if module.get("Dir") else None
            view.origins[name] = _origin(module, root)
            view.imports[name] = set()
        if pending:
            raise ValueError(f"Go omitted requested modules: {', '.join(sorted(pending))}")


def _compare(checkout: Path, member: str, active: _View, off: _View) -> tuple[Rows, Rows]:
    findings: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    for name, origin in active.origins.items():
        if not origin.external_local(checkout):
            continue
        other = off.origins.get(name)
        if other and (other.external_local(checkout) or other.directory == origin.directory):
            continue
        packages = active.imports[name]
        if other:
            state = other.kind
        elif name in off.unresolved or not packages.isdisjoint(off.unresolved):
            state = "unresolved"
        else:
            state = "unknown" if off.unresolved else "absent"
        row = {"from_module": member, "module": name, "packages": sorted(packages),
               "workspace_dir": str(origin.directory), "workspace_kind": origin.kind,
               "off_kind": state, "off_dir": str(other.directory) if other and other.directory else None,
               "off_version": other.version if other and other.version else None}
        (unknown if state == "unknown" else findings).append(row)
    return findings, unknown


def build_report(checkout: Path, module_dir: Path | None = None) -> dict[str, Any]:
    checkout = checkout.resolve(strict=True)
    selected = (checkout / module_dir).resolve(strict=True) if module_dir is not None else None
    if not checkout.is_dir() or (selected and (not selected.is_dir() or not selected.is_relative_to(checkout))):
        raise ValueError("checkout and selected module must be directories within the checkout")
    work = _go(selected or checkout, None, ("env", "GOWORK")).removesuffix("\n")
    members = {} if work in ("", "off") else _members(checkout, selected, str(_absolute(work)))
    findings: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    errors: dict[str, dict[str, str]] = {}
    for name, directory in sorted(members.items()):
        active, off = _view(directory, work), _view(directory, "off")
        required = _requires(directory, work)
        _add_declared(active, directory, work, required)
        _add_declared(off, directory, "off", required)
        confirmed, inconclusive = _compare(checkout, name, active, off)
        findings.extend(confirmed)
        unknown.extend(inconclusive)
        if off.unresolved:
            errors[name] = off.unresolved
    for rows in (findings, unknown):
        rows.sort(key=lambda row: (row["module"], row["from_module"]))
    return {"schema": 1, "checkout": str(checkout), "workspace": work if members else None,
            "modules_checked": sorted(members), "findings": findings, "inconclusive": unknown,
            "off_unresolved": errors, "ok": not (findings or unknown)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.go_workspace_escape",
        description="Compare declared Go requirements and imported dependencies (including tests) "
                    "of in-checkout workspace modules with GOWORK=off. Uses the local Go toolchain "
                    "and cache, without downloads. Unused workspace members are not dependencies.")
    parser.add_argument("--checkout", type=Path, default=Path("."), help="checkout boundary (default: cwd)")
    parser.add_argument("--module-dir", type=Path, help="select one workspace module root, relative to the checkout or absolute")
    parser.add_argument("--strict", action="store_true", help="exit 1 for confirmed findings (inconclusive comparisons exit 2)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _render(report: dict[str, Any]) -> str:
    lines = [f"workspace={report['workspace'] or 'off'} modules_checked={len(report['modules_checked'])} "
             f"findings={len(report['findings'])} inconclusive={len(report['inconclusive'])}"]
    for rows in (report["findings"], report["inconclusive"]):
        for row in rows:
            lines.append(f"{row['from_module']} -> {row['module']}: {row['workspace_dir']} "
                         f"({row['workspace_kind']}); GOWORK=off: {row['off_kind']} {row['off_dir'] or ''}".rstrip())
    for member, errors in report["off_unresolved"].items():
        for package, message in sorted(errors.items()):
            lines.append(f"{member} (GOWORK=off): {package}: {message}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = build_report(args.checkout, args.module_dir)
        text = canon(report) if args.json else _render(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return 2 if report["inconclusive"] else int(args.strict and not report["ok"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


def _dst_module(name: str, directory: Path, kind: str) -> dict[str, Any]:
    module: dict[str, Any] = {"Path": "example.test/" + name, "Dir": str(directory)}
    if kind == "main":
        module["Main"] = True
    else:
        module["Version"] = "v1.0.0"
        if kind == "replace":
            module["Replace"] = {"Path": str(directory), "Dir": str(directory)}
    return module


@dataclass
class _GoSimulation:
    base: Path
    seed: int = 0
    fault: str = ""
    workspace: bool = True

    @property
    def checkout(self) -> Path:
        return self.base / "checkout"

    def _modules(self) -> list[dict[str, Any]]:
        return [_dst_module("app", self.checkout, "main"),
                _dst_module("service", self.checkout / "service", "main"),
                _dst_module("sibling", self.base / "sibling", "main"),
                _dst_module("unused", self.base / "unused", "main")]

    def _packages(self, cwd: Path, off: bool) -> Rows:
        inside = cwd == self.checkout
        root_name = "app" if inside else "service"
        origins = [_dst_module(root_name, cwd, "main")]
        missing: list[str] = []
        if inside:
            for name in ("sibling", "linked"):
                if off:
                    missing.append("example.test/" + name + "/p")
                elif name == "linked":
                    origins.append(_dst_module(name, self.checkout / "link", "replace"))
                else:
                    origins.append(_dst_module(name, self.base / name, "main"))
            origins.extend((_dst_module("shared", self.base / "shared", "replace"),
                            _dst_module("cache", self.base / "cache", "versioned")))
            directory = self.base / ("cache-v1" if off else "replacement")
            origins.append(_dst_module("replacement", directory, "versioned" if off else "replace"))
        elif not off:
            origins.append(_dst_module("sibling", self.base / "sibling", "main"))
        if self.fault == "partial" and off:
            missing = ["example.test/other"]
        rows = [{"ImportPath": module["Path"] + "/p", "Dir": str(Path(module["Dir"]) / "p"),
                 "Module": module} for module in origins]
        rows.extend({"ImportPath": name, "Error": {"Err": "no required module provides package"}}
                    for name in missing)
        return rows

    def go(self, cwd: Path, work: str | None, args: tuple[str, ...]) -> str:
        active = str(self.base / "go.work")
        if args == ("env", "GOWORK"):
            assert work is None
            return active + "\n" if self.workspace else "off\n"
        assert work in (active, "off") and cwd in (self.checkout, self.checkout / "service")
        if args == ("list", "-m", "-json"):
            assert work == active
            rows = self._modules()
        elif args == ("mod", "edit", "-json"):
            required = [{"Path": "example.test/declared"}] if cwd == self.checkout else []
            return canon({"Require": required})
        elif args == ("list", "-m", "-e", "-json", "--", "example.test/declared"):
            directory = self.base / "declared" if work == active else self.checkout / "local"
            rows = [_dst_module("declared", directory, "replace")]
        else:
            assert args == PACKAGE_LIST
            if self.fault == "timeout" and work == "off":
                raise subprocess.TimeoutExpired(("go", *args), 30)
            if self.fault == "corrupt" and work == active:
                return "{}\n{\"Dir\":"
            rows = self._packages(cwd, work == "off")
        random.Random(self.seed).shuffle(rows)
        return "\n".join(map(canon, rows))


def _dst_cli(sim: _GoSimulation, *args: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with patch(__name__ + "._go", sim.go), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(("--checkout", str(sim.checkout), *args))
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_findings(sim: _GoSimulation) -> None:
    code, text, err = _dst_cli(sim, "--json", "--strict")
    report = json.loads(text)
    assert code == 1 and not err and not report["inconclusive"]
    assert report["workspace"] == str(sim.base / "go.work")
    rows = [(r["module"].removeprefix("example.test/"), r["workspace_dir"], r["off_kind"])
            for r in report["findings"]]
    assert rows == [("declared", str(sim.base / "declared"), "local-replace"),
                    ("linked", str(sim.base / "physical"), "unresolved"),
                    ("replacement", str(sim.base / "replacement"), "versioned"),
                    ("sibling", str(sim.base / "sibling"), "unresolved"),
                    ("sibling", str(sim.base / "sibling"), "absent")]
    assert report["findings"][0]["packages"] == []
    assert report["findings"][2]["off_version"] == "v1.0.0"
    sim.seed = 713
    assert _dst_cli(sim, "--json") == (0, text, "")
    target = sim.base / "nested" / "report.json"
    assert _dst_cli(sim, "--out", str(target), "--json", "--strict") == (1, "", "")
    assert target.read_text(encoding="utf-8") == text
    code, text, err = _dst_cli(sim, "--module-dir", "service")
    assert code == 0 and not err and "example.test/service -> example.test/sibling:" in text
    assert "example.test/app" not in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as raw:
        sim = _GoSimulation(Path(raw).resolve())
        (sim.checkout / "service").mkdir(parents=True)
        (sim.base / "physical").mkdir()
        (sim.checkout / "link").symlink_to(sim.base / "physical", target_is_directory=True)
        _dst_findings(sim)
        sim.fault = "partial"
        code, text, err = _dst_cli(sim, "--json")
        partial = json.loads(text)
        assert code == 2 and not err and not partial["ok"]
        assert {r["module"] for r in partial["inconclusive"]} == {"example.test/sibling", "example.test/linked"}
        for sim.fault in ("timeout", "corrupt"):
            code, text, err = _dst_cli(sim, "--json")
            assert code == 2 and not text and "error:" in err
        sim.workspace = False
        code, text, err = _dst_cli(sim, "--strict", "--json")
        clean = json.loads(text)
        assert code == 0 and not err and clean["ok"] and not clean["findings"] and clean["workspace"] is None
        code, text, err = _dst_cli(sim, "--module-dir", "..")
        assert code == 2 and not text and "within the checkout" in err
        code, text, err = _dst_cli(sim, "--help")
        assert code == 0 and not err and "--checkout" in text


if __name__ == "__main__":
    raise SystemExit(main())
