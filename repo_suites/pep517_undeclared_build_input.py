from __future__ import annotations

import argparse
import base64
import hashlib
import importlib
import importlib.metadata
import json
import os
import random
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any

MAX_ENTRIES = 32_768
MAX_SOURCE_BYTES = 512 << 20
MAX_MESSAGE = 1 << 20
MAX_REQUIREMENTS = 256
DIST = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
REQUIREMENT = re.compile(rf"({DIST})(?=\s|\[|[<>=~!(;]|$)")


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _read(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_MESSAGE + 1)
    if len(data) > MAX_MESSAGE:
        raise ValueError(f"oversized input: {path.name}")
    return data


def _requirements(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or len(raw) > MAX_REQUIREMENTS:
        raise ValueError("expected a bounded list of build requirements")
    for req in raw:
        if not isinstance(req, str) or len(req) > 2048 or not REQUIREMENT.match(req):
            raise ValueError(f"invalid build requirement: {str(req)[:100]!r}")
        if "@" in req.partition(";")[0]:
            raise ValueError("direct references are not wheelhouse requirements")
    return tuple(raw)


@dataclass(frozen=True)
class BuildSystem:
    requires: tuple[str, ...]
    backend: str
    paths: tuple[str, ...]


def _system(source: Path) -> BuildSystem:
    table = tomllib.loads(_read(source / "pyproject.toml").decode()).get("build-system")
    if not isinstance(table, dict):
        raise ValueError("expected a [build-system] table in pyproject.toml")
    backend = table.get("build-backend")
    if not isinstance(backend, str) or not backend or len(backend) > 512:
        raise ValueError("expected an explicit PEP 517 build-backend")
    paths = table.get("backend-path", [])
    if not isinstance(paths, list) or len(paths) > 64:
        raise ValueError("expected a bounded backend-path array")
    for raw in paths:
        if not isinstance(raw, str) or not raw or Path(raw).is_absolute():
            raise ValueError("backend-path entries must be relative paths")
        if not (source / raw).resolve().is_relative_to(source):
            raise ValueError("backend-path escapes the source tree")
    return BuildSystem(_requirements(table.get("requires")), backend, tuple(paths))


def _copy_source(source: Path, dest: Path) -> None:
    assert source.is_absolute() and not dest.exists() and not dest.is_relative_to(source)
    dest.mkdir()
    dirs = [source]
    count = size = 0
    for directory in dirs:
        with os.scandir(directory) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ENTRIES:
                    raise ValueError("source tree entry limit exceeded")
                path = Path(entry.path)
                target = dest / path.relative_to(source)
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    if len(target.relative_to(dest).parts) > 64:
                        raise ValueError("source tree depth limit exceeded")
                    target.mkdir()
                    dirs.append(path)
                elif stat.S_ISREG(info.st_mode):
                    size += info.st_size
                    if size > MAX_SOURCE_BYTES:
                        raise ValueError("source tree byte limit exceeded")
                    shutil.copy2(path, target)
                elif stat.S_ISLNK(info.st_mode):
                    link = path.readlink()
                    if link.is_absolute() or not path.resolve().is_relative_to(source):
                        raise ValueError(f"external source symlink: {path}")
                    target.symlink_to(link)
                else:
                    raise ValueError(f"unsupported source file: {path}")
    for directory in reversed(dirs):
        shutil.copystat(directory, dest / directory.relative_to(source))


def _inventory() -> dict[str, str]:
    packages: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = _name(dist.metadata["Name"])
        if len(packages) >= 4096 or name in packages:
            raise ValueError("ambiguous or oversized build environment")
        packages[name] = dist.version
    return packages


def _backend_paths(raw: str) -> list[str]:
    paths = json.loads(raw)
    assert isinstance(paths, list) and len(paths) <= 64
    root = Path.cwd()
    dirs = [(root / path).resolve() for path in paths]
    if not all(path.is_relative_to(root) and path.is_dir() for path in dirs):
        raise ValueError("backend-path does not identify in-tree directories")
    return [str(path) for path in dirs]


def _backend(spec: str, paths: Sequence[str]) -> Any:
    module, colon, attrs = spec.partition(":")
    parts = attrs.split(".") if colon else []
    if not all(part.isidentifier() for part in (*module.split("."), *parts)):
        raise ValueError("invalid backend reference")
    backend: Any = importlib.import_module(module)
    if paths:
        origin = getattr(backend, "__file__", None)
        if not origin or not any(Path(origin).resolve().is_relative_to(path) for path in paths):
            raise ValueError("backend did not load from backend-path")
    for part in parts:
        backend = getattr(backend, part)
    return backend


def _built_wheel(directory: str, filename: object) -> str:
    if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".whl"):
        raise ValueError("build_wheel did not return a wheel basename")
    path = Path(directory) / filename
    fields = filename[:-4].split("-")
    if len(fields) not in (5, 6) or path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
        raise ValueError("build_wheel did not produce the named wheel")
    info = f"{fields[0]}-{fields[1]}.dist-info/"
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > MAX_ENTRIES or sum(m.file_size for m in members) > MAX_SOURCE_BYTES:
            raise ValueError("wheel exceeds inspection limits")
        for name in ("METADATA", "WHEEL", "RECORD"):
            archive.getinfo(info + name)
        if archive.getinfo(info + "METADATA").file_size > MAX_MESSAGE or archive.testzip() is not None:
            raise ValueError("unreadable wheel contents")
        metadata = BytesHeaderParser().parsebytes(archive.read(info + "METADATA"))
        if _name(metadata.get("Name", "")) != _name(fields[0]) or not metadata.get("Version"):
            raise ValueError("wheel metadata does not identify the built distribution")
    return filename


def _provides(missing: str, package: str) -> bool:
    assert package and missing
    module = importlib.import_module(missing)
    spec = module.__spec__
    if spec is None:
        return False
    origin = Path(spec.origin).resolve() if spec.origin and spec.has_location else None
    locations = list(spec.submodule_search_locations or ()) if spec.origin is None else []
    if len(locations) > 64:
        raise ValueError("too many namespace locations")
    dist = importlib.metadata.distribution(package)
    root = dist.locate_file("")
    if not isinstance(root, Path):
        return False
    files = dist.files or []
    if len(files) > MAX_ENTRIES:
        raise ValueError("candidate file list exceeds inspection limit")
    for file in files:
        path = (root / file).resolve()
        if path == origin or any(path.is_relative_to(location) for location in locations):
            return True
    return False


def _hook_main(args: Sequence[str]) -> int:
    assert len(args) == 7
    stage, result, directory, backend, paths_json, missing, candidate = args
    assert stage in {"requires", "wheel", "probe"}
    row: dict[str, Any] = {"packages": {}, "detail": "", "status": "hook_failed",
                           "missing_import": None, "value": None}
    calling = False
    try:
        row["packages"] = _inventory()
        paths = _backend_paths(paths_json)
        sys.path[:0] = paths
        if stage == "probe":
            row["value"] = _provides(missing, candidate)
        else:
            calling = True
            obj = _backend(backend, paths)
            if stage == "requires":
                hook = getattr(obj, "get_requires_for_build_wheel", None)
                row["value"] = list(_requirements(hook({}))) if hook is not None else []
            else:
                filename = obj.build_wheel(directory, {})
                calling = False
                row["value"] = _built_wheel(directory, filename)
        row["status"] = "ok"
    except (Exception, SystemExit) as exc:
        row["detail"] = f"{type(exc).__name__}: {exc}"[:1024]
        if (calling and isinstance(exc, ModuleNotFoundError) and exc.name and len(exc.name) <= 512
                and all(part.isidentifier() for part in exc.name.split("."))):
            row.update(status="missing_import", missing_import=exc.name)
    Path(result).write_text(json.dumps(row), encoding="utf-8")
    return 0


@dataclass(frozen=True)
class Trial:
    root: Path
    wheelhouse: Path
    uv: str
    deadline: float

    @property
    def python(self) -> Path:
        return self.root / "venv/bin/python"

    def run(self, args: Sequence[str | Path], cwd: Path) -> None:
        env = {"PATH": f"{self.python.parent}{os.pathsep}{os.defpath}", "HOME": str(self.root / "home"),
               "TMPDIR": str(self.root / "tmp"), "VIRTUAL_ENV": str(self.python.parents[1]),
               "LC_ALL": "C", "SOURCE_DATE_EPOCH": "315532800", "PYTHONNOUSERSITE": "1",
               "PIP_NO_INDEX": "1", "PIP_CONFIG_FILE": os.devnull, "UV_OFFLINE": "1",
               "UV_NO_CONFIG": "1", "UV_NO_PYTHON_DOWNLOADS": "1"}
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("build timeout")
        with tempfile.TemporaryFile() as log, subprocess.Popen(
            args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as child:
            try:
                code = child.wait(remaining)
            except subprocess.TimeoutExpired as exc:
                os.killpg(child.pid, signal.SIGKILL)
                raise TimeoutError("build timeout") from exc
            if code:
                log.seek(max(0, log.tell() - 1024))
                raise ValueError(f"exit {code}: {log.read(1024).decode(errors='replace').strip()}")

    def install(self, requirements: Sequence[str], *, no_deps: bool = False) -> None:
        assert len(requirements) <= MAX_REQUIREMENTS * 2
        if requirements:
            flags = ["--no-deps"] if no_deps else []
            self.run([self.uv, "pip", "install", "--python", self.python, "--offline", "--no-index",
                      "--no-cache", "--no-config", "--only-binary", ":all:", "--link-mode", "copy",
                      "--find-links", self.wheelhouse, *flags, "--", *requirements], self.root)

    def hook(self, stage: str, system: BuildSystem, missing: str, package: str) -> dict[str, Any]:
        assert stage in {"requires", "wheel", "probe"}
        result = self.root / f"{stage}.json"
        self.run([self.python, "-I", Path(__file__).resolve(), "--hook", stage, result,
                  self.root / "wheels", system.backend, json.dumps(system.paths), missing, package],
                 self.root / "source")
        return json.loads(_read(result))


def _build(trial: Trial, system: BuildSystem, package: str, missing: str) -> dict[str, Any]:
    row: dict[str, Any] = {"stage": "setup", "status": "build_failed", "detail": "", "packages": {},
                           "missing_import": None, "dynamic_requires": [], "wheel": None,
                           "provides_import": False}
    try:
        for name in ("home", "tmp", "wheels"):
            (trial.root / name).mkdir()
        trial.run([sys.executable, "-I", "-m", "venv", "--without-pip", trial.root / "venv"], trial.root)
        trial.install(system.requires)
        if package:
            row["stage"] = "install_candidate"
            trial.install([package], no_deps=True)
        for stage in ("requires", "wheel"):
            row["stage"] = stage
            data = trial.hook(stage, system, "", "")
            row.update({key: data[key] for key in ("packages", "missing_import", "detail", "status")})
            if row["status"] != "ok":
                return row
            if stage == "requires":
                row["stage"] = "install_dynamic"
                dynamic = _requirements(data["value"])
                row["dynamic_requires"] = list(dynamic)
                if dynamic:
                    trial.install((*system.requires, *dynamic))
            else:
                row["wheel"] = data["value"]
        if missing:
            assert package and row["wheel"]
            row["stage"] = "probe"
            proof = trial.hook("probe", system, missing, package)
            row["provides_import"] = proof["status"] == "ok" and proof["value"] is True
            row["detail"] = proof["detail"]
        row["stage"] = "wheel"
    except (OSError, ValueError) as exc:
        row.update(status="timeout" if isinstance(exc, TimeoutError) else "build_failed", detail=str(exc))
    return row


def _verdict(base: dict[str, Any], extra: dict[str, Any], system: BuildSystem, package: str) -> tuple[str, str]:
    if base["status"] == "ok":
        return "baseline_succeeded", "the declared inputs produced a wheel"
    if base["status"] != "missing_import" or not base["missing_import"]:
        return "inconclusive", "the baseline did not fail on a missing build import"
    if extra["status"] != "ok":
        return "inconclusive", "the augmented build did not produce a wheel"
    for req in (*system.requires, *base["dynamic_requires"], *extra["dynamic_requires"]):
        match = REQUIREMENT.match(req)
        assert match is not None
        if _name(match[1]) == package:
            return "inconclusive", "the package occurs in the static or dynamic build requirements"
    before, after = base["packages"], extra["packages"]
    if package in before or package not in after or len(after) != len(before) + 1 or not before.items() <= after.items():
        return "inconclusive", "the installed distribution change was not just the candidate"
    if not extra["provides_import"]:
        return "inconclusive", "the added distribution did not supply the missing import"
    return "undeclared_build_input", "only the candidate was added; it supplied the missing import and the build succeeded"


def build_report(project: Path, wheelhouse: Path, package: str, *, timeout: float = 60.0) -> dict[str, Any]:
    project, wheelhouse = project.resolve(strict=True), wheelhouse.resolve(strict=True)
    if not project.is_dir() or not wheelhouse.is_dir():
        raise ValueError("project and wheelhouse must be directories")
    if len(package) > 200 or not re.fullmatch(DIST, package):
        raise ValueError("candidate must be one distribution name, without extras or version")
    if not 0 < timeout <= 3600:
        raise ValueError("timeout must be in (0, 3600] seconds")
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("uv is required to install local wheels")
    package = _name(package)
    with tempfile.TemporaryDirectory(prefix="pep517-compare-") as temp:
        root = Path(temp).resolve()
        if root.is_relative_to(project):
            raise ValueError("temporary directory must be outside the project")
        seed, work = root / "snapshot", root / "run"
        _copy_source(project, seed)
        system = _system(seed)
        work.mkdir()
        _copy_source(seed, work / "source")
        base = _build(Trial(work, wheelhouse, uv, time.monotonic() + timeout), system, "", "")
        shutil.rmtree(work)
        work.mkdir()
        seed.rename(work / "source")
        extra = _build(Trial(work, wheelhouse, uv, time.monotonic() + timeout), system, package,
                       base["missing_import"] or "")
    status, reason = _verdict(base, extra, system, package)
    return {"schema": 1, "status": status, "ok": status == "baseline_succeeded", "reason": reason,
            "candidate": package, "declared_requires": list(system.requires), "baseline": base,
            "augmented": extra, "undeclared_package": package if status == "undeclared_build_input" else None}


def format_text(report: dict[str, Any]) -> str:
    lines = [f"{report['status']}: {report['reason']}"]
    for key in ("baseline", "augmented"):
        run = report[key]
        evidence = run["missing_import"] or run["wheel"] or run["detail"]
        lines.append(f"{key} ({run['stage']}): {run['status']} {evidence}")
    if report["undeclared_package"]:
        lines.append(f"undeclared package: {report['undeclared_package']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.pep517_undeclared_build_input",
                                     description="Compare two offline PEP 517 wheel builds of a trusted source tree.",
                                     epilog="Installs use only local wheels. Backend code runs as you, not in a network sandbox.")
    parser.add_argument("project", type=Path, help="source directory with an explicit PEP 517 build system")
    parser.add_argument("wheelhouse", type=Path, help="fixed directory of offline build wheels")
    parser.add_argument("package", help="one candidate distribution to add without dependencies")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for a finding or an inconclusive baseline failure")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds per build (default: 60)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    from .rt_common import canon

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.project, args.wheelhouse, args.package, timeout=args.timeout)
        text = canon(report) if args.json else format_text(report)
        if args.out:
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
        return int(args.strict and not report["ok"])
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))


def _dst_wheel(root: Path, name: str, module: str, dependency: str = "") -> str:
    stem = f"{_name(name).replace('-', '_')}-1.0"
    info = f"{stem}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
    if dependency:
        meta += f"Requires-Dist: {dependency}\n"
    files = {f"{module}.py": b"VALUE = 1\n", f"{info}/METADATA": meta.encode(),
             f"{info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: dst\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    records = []
    for path, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        records.append(f"{path},sha256={digest},{len(data)}\n")
    files[f"{info}/RECORD"] = ("".join(records) + f"{info}/RECORD,,\n").encode()
    filename = f"{stem}-py3-none-any.whl"
    with zipfile.ZipFile(root / filename, "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)
    return filename


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=root) as temp:
        project, wheels = Path(temp) / "project", Path(temp) / "wheels"
        project.mkdir()
        wheels.mkdir()
        rng = random.Random(517)
        module = f"helper_{rng.getrandbits(24):06x}"
        package = "Hidden.Pkg_Tools"
        _dst_wheel(wheels, package, module, "transitive-dep")
        _dst_wheel(wheels, "transitive-dep", "transitive_marker")
        artifact = _dst_wheel(project, "built-demo", "demo")
        guard = "assert not importlib.util.find_spec('transitive_marker')"
        cases = [
            ([], "return []", f"import {module}; {guard}", "undeclared_build_input"),
            ([], f"import {module}; return []", "pass", "undeclared_build_input"),
            ([], "return []", "import absent_module", "inconclusive"),
            ([], "return []", f"if not importlib.util.find_spec('{module}'): raise RuntimeError('No module named fake')", "inconclusive"),
            ([], "return []", "pass", "baseline_succeeded"),
            ([package], "return []", f"import {module}", "baseline_succeeded"),
            ([], f"return ['{package}']", f"import {module}", "baseline_succeeded"),
            ([], f"import {module}; return ['transitive-dep']", "pass", "inconclusive"),
            ([], f"import {module}; return ['hidden-pkg-tools']", "pass", "inconclusive"),
            ([], "return []", f"if not importlib.util.find_spec('{module}'): import absent_module", "inconclusive"),
            ([], "return []", f"import {module}; return 'missing-1-py3-none-any.whl'", "inconclusive"),
        ]
        rng.shuffle(cases)
        for declared, dynamic, body, expected in cases:
            (project / "pyproject.toml").write_text(
                f'[build-system]\nrequires = {json.dumps(declared)}\nbuild-backend = "backend"\nbackend-path = ["."]\n')
            (project / "backend.py").write_text(
                "import importlib.util, shutil\nfrom pathlib import Path\n"
                f"def get_requires_for_build_wheel(config_settings):\n    {dynamic}\n"
                "def build_wheel(wheel_directory, config_settings):\n"
                "    marker = Path('already-ran')\n    assert not marker.exists()\n    marker.touch()\n"
                f"    {body}\n    shutil.copyfile('{artifact}', Path(wheel_directory) / '{artifact}')\n"
                f"    return '{artifact}'\n")
            report = build_report(project, wheels, package)
            assert report["status"] == expected, (body, dynamic, report)
            assert report["undeclared_package"] == ("hidden-pkg-tools" if expected == "undeclared_build_input" else None)
            if expected == "undeclared_build_input":
                assert report["baseline"]["missing_import"] == module and report["augmented"]["wheel"] == artifact
                assert report["augmented"]["packages"] == {"hidden-pkg-tools": "1.0"}
            assert not (project / "already-ran").exists()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--hook"] and __package__ is None:
        raise SystemExit(_hook_main(sys.argv[2:]))
    raise SystemExit(main())
