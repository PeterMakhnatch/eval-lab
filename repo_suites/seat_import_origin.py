from __future__ import annotations

import argparse
import ast
import json
import os
import random
import subprocess
import sys
import tempfile
import venv
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

MAX_MODULE_PARTS = 128
MAX_MODULE_CHARS = 1024
MAX_PATHS = 256
PROBE_TIMEOUT_SECONDS = 15
MAX_PROBE_BYTES = 1 << 20
MAX_DIAGNOSTIC_BYTES = 8192

PROBE = r'''
import os
import site
import sys
from importlib.util import find_spec

name, output, limit = sys.argv[1:]
max_paths = int(limit)
python = sys.executable
sites = site.getsitepackages()
user_site = site.getusersitepackages()
if user_site:
    sites.append(user_site)
if len(sites) > max_paths:
    raise ValueError("too many interpreter site directories")
sites = sorted({os.path.realpath(path) for path in sites})
try:
    spec = find_spec(name)
except ModuleNotFoundError as exc:
    if not exc.name or not (name == exc.name or name.startswith(exc.name + ".")):
        raise
    spec = None
origin = None
locations = []
if spec is not None:
    if spec.has_location and spec.origin is not None:
        origin = os.path.realpath(spec.origin)
    elif spec.origin is None and spec.submodule_search_locations is not None:
        paths = spec.submodule_search_locations
        if len(paths) > max_paths:
            raise ValueError("too many namespace search locations")
        locations = [os.path.realpath(path) for path in paths]
report = {
    "found": spec is not None,
    "origin": origin,
    "locations": locations,
    "sites": sites,
    "python": python,
}
with open(output, "w", encoding="ascii") as stream:
    stream.write(ascii(report))
'''


def _module_name(raw: str) -> str:
    if not 0 < len(raw) <= MAX_MODULE_CHARS:
        raise argparse.ArgumentTypeError(f"expected 1 to {MAX_MODULE_CHARS} module name characters")
    parts = raw.split(".")
    if len(parts) > MAX_MODULE_PARTS or not all(part.isidentifier() for part in parts):
        raise argparse.ArgumentTypeError("expected a dotted Python import name")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_import_origin",
        description=(
            "Find the module origin in the selected Python interpreter without explicitly "
            "importing the target. Interpreter startup and trusted dotted parent code can run. "
            "Installed means the interpreter's site directories, not arbitrary external paths."
        ),
    )
    parser.add_argument("--module", required=True, type=_module_name, help="dotted project module name")
    parser.add_argument("--checkout", type=Path, default=Path.cwd(), help="source checkout (default: current directory)")
    parser.add_argument("--cwd", type=Path, help="Python working directory (default: checkout)")
    parser.add_argument("--python", default=sys.executable, metavar="EXECUTABLE", help="seat interpreter (default: current Python)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless status is checkout")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _directory(path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"not a directory: {path}")
    return resolved


def _executable(raw: str) -> str:
    if not raw:
        raise ValueError("empty Python executable")
    if os.sep in raw or (os.altsep is not None and os.altsep in raw):
        return raw if os.path.isabs(raw) else os.path.join(os.getcwd(), raw)
    return raw


def _probe_data(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_PROBE_BYTES + 1)
    if len(raw) > MAX_PROBE_BYTES:
        raise ValueError("Python probe report is too large")
    try:
        report = ast.literal_eval(raw.decode("utf-8"))
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ValueError("invalid Python probe report") from exc
    if not isinstance(report, dict) or report.keys() != {
        "found",
        "origin",
        "locations",
        "sites",
        "python",
    }:
        raise ValueError("invalid Python probe report fields")
    if not isinstance(report["found"], bool) or not isinstance(report["python"], str):
        raise ValueError("invalid Python probe report values")
    if not Path(report["python"]).is_absolute():
        raise ValueError("invalid Python probe executable path")
    origin = report["origin"]
    if origin is not None and (not isinstance(origin, str) or not Path(origin).is_absolute()):
        raise ValueError("invalid module origin")
    for key in ("locations", "sites"):
        values = report[key]
        if not isinstance(values, list) or len(values) > MAX_PATHS:
            raise ValueError(f"invalid Python probe {key}")
        if not all(isinstance(value, str) and Path(value).is_absolute() for value in values):
            raise ValueError(f"invalid Python probe {key} paths")
    if not report["found"] and (origin is not None or report["locations"]):
        raise ValueError("missing module has an origin or locations")
    if origin is not None and report["locations"]:
        raise ValueError("module has both an origin and namespace locations")
    return report


def _probe(module: str, cwd: Path, python: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="seat-import-origin-") as temporary:
        report_path = Path(temporary) / "probe.txt"
        with tempfile.TemporaryFile() as errors:
            try:
                completed = subprocess.run(
                    [_executable(python), "-B", "-c", PROBE, module, str(report_path), str(MAX_PATHS)],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=errors,
                    timeout=PROBE_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError(f"Python probe timed out after {PROBE_TIMEOUT_SECONDS}s") from exc
            if completed.returncode != 0:
                size = errors.seek(0, os.SEEK_END)
                errors.seek(max(0, size - MAX_DIAGNOSTIC_BYTES))
                diagnostic = errors.read(MAX_DIAGNOSTIC_BYTES).decode("utf-8", errors="replace")
                lines = diagnostic.rstrip().splitlines()
                detail = lines[-1] if lines else "no diagnostic"
                raise ValueError(f"Python probe exited {completed.returncode}: {detail}")
        if not report_path.is_file():
            raise ValueError("Python probe did not produce a report")
        return _probe_data(report_path)


def _path_status(path: Path, checkout: Path, sites: Sequence[Path]) -> str:
    assert path.is_absolute() and checkout.is_absolute()
    if any(path.is_relative_to(site) for site in sites):
        return "installed"
    if path.is_relative_to(checkout):
        return "checkout"
    return "external"


def _status(probe: Mapping[str, Any], checkout: Path) -> str:
    if not probe["found"]:
        return "missing"
    sites = tuple(Path(path) for path in probe["sites"])
    if probe["origin"] is not None:
        return _path_status(Path(probe["origin"]), checkout, sites)
    kinds = {_path_status(Path(path), checkout, sites) for path in probe["locations"]}
    if len(kinds) > 1:
        return "mixed"
    return next(iter(kinds), "external")


def build_report(module: str, checkout: Path, cwd: Path, python: str) -> dict[str, Any]:
    checkout = _directory(checkout)
    cwd = _directory(cwd)
    probe = _probe(_module_name(module), cwd, python)
    return {
        "module": module,
        "checkout": str(checkout),
        "python": probe["python"],
        "cwd": str(cwd),
        "status": _status(probe, checkout),
        "origin": probe["origin"],
        "locations": probe["locations"],
    }


def format_text(report: Mapping[str, Any]) -> str:
    return "\n".join(
        f"{key}: {report[key]}"
        for key in ("module", "status", "checkout", "python", "cwd", "origin", "locations")
    )


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return int(args.strict and report["status"] != "checkout")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.module, args.checkout, args.cwd or args.checkout, args.python)
        return _emit(args, report)
    except (OSError, ValueError, RuntimeError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))


def _dst_capture(*argv: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_json(argv: tuple[str, ...], status: str, origin: Path | None, locations: tuple[Path, ...] = ()) -> str:
    code, output, errors = _dst_capture(*argv, "--json", "--strict")
    assert code == int(status != "checkout") and not errors, (code, output, errors)
    report = json.loads(output)
    assert report["status"] == status, report
    assert report["origin"] == (str(origin.resolve()) if origin else None), report
    assert report["locations"] == [str(path.resolve()) for path in locations], report
    assert report["module"] == argv[argv.index("--module") + 1]
    assert Path(report["checkout"]) == Path(argv[argv.index("--checkout") + 1]).resolve()
    cwd = "--cwd" if "--cwd" in argv else "--checkout"
    assert Path(report["cwd"]) == Path(argv[argv.index(cwd) + 1]).resolve()
    assert Path(report["python"]) == Path(argv[argv.index("--python") + 1])
    assert output == canon(report) + "\n"
    return output


def _dst_replay(argv: tuple[str, ...], local: Path, installed: Path, seed: int) -> tuple[str, ...]:
    states = ["checkout", "installed", "fault"]
    random.Random(seed).shuffle(states)
    records = []
    init = local / "__init__.py"
    for state in states:
        if state == "installed":
            init.unlink(missing_ok=True)
            records.append(_dst_json(argv, state, installed / "probe.py"))
        elif state == "checkout":
            init.write_text("print('loading parent')\n", encoding="utf-8")
            records.append(_dst_json(argv, state, local / "probe.py"))
        else:
            init.write_text("import seat_origin_dst_absent_dependency\n", encoding="utf-8")
            code, output, errors = _dst_capture(*argv, "--json")
            assert code == 2 and not output and "seat_origin_dst_absent_dependency" in errors
            records.append(errors)
    return tuple(records)


def _dst_paths(base: tuple[str, ...], checkout: Path, outside: Path, site: Path) -> None:
    name = "seat_origin_dst_ns"
    portions = (checkout / name, site / name)
    for portion in portions:
        portion.mkdir()
    _dst_json((*base, "--module", name), "mixed", None, portions)
    _dst_json((*base, "--cwd", str(outside), "--module", name), "installed", None, portions[1:])
    source = outside / "seat_origin_dst_external.py"
    source.write_text("", encoding="utf-8")
    _dst_json((*base, "--cwd", str(outside), "--module", source.stem), "external", source)


def _dst_fixture(root: Path) -> None:
    checkout, outside = root / "checkout", root / "checkout-sibling"
    checkout.mkdir()
    outside.mkdir()
    env_root = checkout / ".venv"
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(env_root)
    python = env_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    result = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        cwd=outside, capture_output=True, text=True, check=True, timeout=5,
    )
    site = Path(result.stdout.strip()).resolve()
    assert site.is_relative_to(checkout) and site.is_dir()
    name = "seat_origin_dst_pkg"
    local, installed = checkout / name, site / name
    for package in (local, installed):
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "probe.py").write_text("raise RuntimeError('executed target')\n", encoding="utf-8")
    base = ("--checkout", str(checkout), "--python", str(python))
    argv = (*base, "--module", name + ".probe")
    _dst_json((*argv, "--cwd", str(outside)), "installed", installed / "probe.py")
    assert _dst_replay(argv, local, installed, 202607) == _dst_replay(argv, local, installed, 202607)
    (local / "__init__.py").write_text("", encoding="utf-8")
    missing = (*base, "--module", name + ".absent")
    _dst_json(missing, "missing", None)
    _dst_json((*base, "--module", "seat_origin_dst_absent_top.probe"), "missing", None)
    _dst_paths(base, checkout, outside, site)
    code, output, errors = _dst_capture(*missing, "--json")
    assert code == 0 and not errors and json.loads(output)["status"] == "missing"
    code, output, errors = _dst_capture(*argv)
    assert code == 0 and not errors and "checkout" in output and name in output
    assert str((local / "probe.py").resolve()) in output
    target = root / "reports" / "origin.json"
    expected = _dst_json(argv, "checkout", local / "probe.py")
    code, output, errors = _dst_capture(*argv, "--json", "--out", str(target))
    assert code == 0 and not errors and output == target.read_text(encoding="utf-8") == expected
    for invalid in (("--module", "bad-name"), (*argv, "--cwd", str(root / "absent"))):
        code, output, errors = _dst_capture(*invalid)
        assert code == 2 and not output and errors.strip()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, output, errors = _dst_capture("--help")
    assert code == 0 and not errors and "--module" in output and "--strict" in output
    clean_env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    with patch.dict(os.environ, clean_env, clear=True), tempfile.TemporaryDirectory(dir=root) as raw:
        _dst_fixture(Path(raw).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
