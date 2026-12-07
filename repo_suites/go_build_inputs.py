from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

GO_TIMEOUT = 15
MAX_REQUIRED = 4096
MAX_TAGS = 256
MAX_PATH_BYTES = 4096
MAX_OUTPUT_CHARS = 16 * 1024 * 1024
MAX_PACKAGE_FILES = 100_000
_PLATFORM = re.compile(r"[A-Za-z0-9_]+")
_TAG = re.compile(r"[A-Za-z0-9_.]+")
_JSON_FIELDS = "Dir,GoFiles,CgoFiles,IgnoredGoFiles,InvalidGoFiles,Error,Incomplete"


def _platform(value: str, name: str) -> str:
    if not isinstance(value, str) or not _PLATFORM.fullmatch(value):
        raise ValueError(f"invalid {name}: {value!r}")
    return value


def _paths(required: Sequence[str]) -> list[str]:
    if isinstance(required, (str, bytes)) or not required:
        raise ValueError("required must contain at least one Go file")
    if len(required) > MAX_REQUIRED:
        raise ValueError(f"required exceeds {MAX_REQUIRED} files")
    result = set()
    for raw in required:
        if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > MAX_PATH_BYTES:
            raise ValueError(f"invalid required Go file: {raw!r}")
        path = Path(raw)
        if (path.anchor or ".." in path.parts or any(char in raw for char in ("\\", "\0", "\n"))
                or not raw.endswith(".go") or raw.endswith("_test.go")):
            raise ValueError(f"expected a relative Go implementation file: {raw!r}")
        result.add(path.as_posix())
    return sorted(result)


def _tags(tags: Sequence[str]) -> list[str]:
    if isinstance(tags, (str, bytes)) or len(tags) > MAX_TAGS:
        raise ValueError(f"tags must be a sequence of at most {MAX_TAGS} tags")
    result = set()
    for tag in tags:
        if not isinstance(tag, str) or not _TAG.fullmatch(tag):
            raise ValueError(f"invalid Go build tag: {tag!r}")
        result.add(tag)
    return sorted(result)


def _one_package(text: str) -> dict[str, Any]:
    if len(text) > MAX_OUTPUT_CHARS:
        raise ValueError("go list output exceeds 16 Mi characters")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("go list returned a non-object package")
    return value


def _detail(value: Any, limit: int = 240) -> str:
    if isinstance(value, dict):
        value = value.get("Err", "package error")
    return " ".join(str(value or "package error").split())[:limit]


def _list_package(root: Path, parent: str, tags: Sequence[str], env: dict[str, str]) -> dict[str, Any]:
    argument = "." if parent == "." else f"./{parent}"
    command = ["go", "list", "-e", f"-json={_JSON_FIELDS}"]
    if tags:
        command.extend(["-tags", ",".join(tags)])
    command.extend(["--", argument])
    try:
        done = subprocess.run(
            command, cwd=str(root), env=env, capture_output=True, text=True,
            timeout=GO_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"go list timed out after {GO_TIMEOUT}s") from exc
    if done.returncode != 0:
        raise ValueError(f"go list exited {done.returncode}: {_detail(done.stderr)}")
    package = _one_package(done.stdout)
    if not package.get("Dir") and package.get("Error"):
        raise ValueError(_detail(package["Error"]))
    if not isinstance(package.get("Dir"), str) or Path(package["Dir"]) != root / parent:
        raise ValueError("go list returned a different package directory")
    return package


def _file_set(package: dict[str, Any], field: str) -> set[str]:
    values = package.get(field, [])
    if (not isinstance(values, list) or len(values) > MAX_PACKAGE_FILES
            or not all(isinstance(value, str) for value in values)):
        raise ValueError(f"go list returned invalid {field}")
    return set(values)


def _classify(package: dict[str, Any], files: list[str], parent: str, report: dict[str, Any]) -> None:
    selected = _file_set(package, "GoFiles")
    selected.update(_file_set(package, "CgoFiles"))
    ignored = _file_set(package, "IgnoredGoFiles")
    invalid = _file_set(package, "InvalidGoFiles")
    broken = package.get("Error") or package.get("Incomplete")
    if broken:
        reason = _detail(package["Error"]) if package.get("Error") else "incomplete package"
        report["errors"].append(f"{parent}: {reason}")
    for name in files:
        basename = Path(name).name
        if basename in invalid:
            report["unverified"].append(name)
            report["errors"].append(f"{name}: Go reported an invalid source file")
        elif basename in selected:
            report["included"].append(name)
        elif basename in ignored or not broken:
            report["excluded"].append(name)
        else:
            report["unverified"].append(name)


def build_report(root: Path, required: Sequence[str], goos: str, goarch: str, tags: Sequence[str], cgo: str) -> dict[str, Any]:
    try:
        base = Path(root).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve root: {root}") from exc
    if not base.is_dir():
        raise ValueError(f"root is not a directory: {root}")
    names = _paths(required)
    goos = _platform(goos, "GOOS")
    goarch = _platform(goarch, "GOARCH")
    build_tags = _tags(tags)
    if cgo not in ("0", "1"):
        raise ValueError("cgo must be '0' or '1'")
    report: dict[str, Any] = {
        "goos": goos, "goarch": goarch, "tags": build_tags, "cgo": cgo,
        "included": [], "excluded": [], "missing": [], "unverified": [], "errors": [],
    }
    grouped: dict[str, list[str]] = {}
    for name in names:
        if (base / name).is_file():
            grouped.setdefault(Path(name).parent.as_posix(), []).append(name)
        else:
            report["missing"].append(name)
    env = os.environ.copy()
    env.update(GOOS=goos, GOARCH=goarch, CGO_ENABLED=cgo, GOFLAGS="", GOENV="off")
    assert len(grouped) <= len(names) <= MAX_REQUIRED
    for parent in sorted(grouped):
        files = grouped[parent]
        try:
            _classify(_list_package(base, parent, build_tags, env), files, parent, report)
        except (ValueError, OSError) as exc:
            report["errors"].append(f"{parent}: {exc}")
            report["unverified"].extend(files)
    groups = ("included", "excluded", "missing", "unverified")
    assert sum(len(report[key]) for key in groups) == len(names)
    for key in (*groups, "errors"):
        report[key].sort()
    report["ok"] = len(report["included"]) == len(names) and not report["errors"]
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.go_build_inputs",
        description="Check which required .go files their owning packages select for the verifier.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Go project root (default: .)")
    parser.add_argument("--required", action="append", required=True, metavar="FILE",
                        help="required implementation file relative to the root; repeat for each file")
    parser.add_argument("--goos", required=True, help="verifier target OS, for example linux")
    parser.add_argument("--goarch", required=True, help="verifier target architecture, for example amd64")
    parser.add_argument("--tags", default="", metavar="TAG,...", help="verifier build tags (default: none)")
    parser.add_argument("--cgo", choices=("0", "1"), required=True, help="verifier CGO_ENABLED value")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for findings or a failed lookup")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text_report(report: dict[str, Any]) -> str:
    tags = ",".join(report["tags"]) or "(none)"
    lines = [f"Go build inputs: {report['goos']}/{report['goarch']} tags={tags} CGO_ENABLED={report['cgo']}"]
    for key in ("included", "excluded", "missing", "unverified", "errors"):
        lines.extend(f"{key}: {value}" for value in report[key])
    lines.append("PASS" if report["ok"] else "FAIL")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        tags = args.tags.split(",") if args.tags else ()
        report = build_report(args.root, args.required, args.goos, args.goarch, tags, args.cgo)
        text = canon(report) if args.json else _text_report(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(text)
    return int(args.strict and not report["ok"])


_DST_FILES = (
    "alpha/cgo.go", "alpha/common.go", "alpha/feature.go", "alpha/platform.go",
    "beta/absent.go", "beta/common.go", "beta/platform.go",
)


def _dst_package(directory: Path, env: dict[str, str], tags: list[str], fault: str) -> dict[str, Any]:
    files, cgo, ignored = ["common.go"], [], []
    if directory.name == "alpha":
        (cgo if env["CGO_ENABLED"] == "1" else ignored).append("cgo.go")
        (files if env["GOARCH"] == "amd64" else ignored).append("platform.go")
        (files if "feature" in tags else ignored).append("feature.go")
    else:
        assert directory.name == "beta"
        (files if env["GOOS"] == "windows" else ignored).append("platform.go")
    package: dict[str, Any] = {
        "Dir": str(directory), "GoFiles": files, "CgoFiles": cgo, "IgnoredGoFiles": ignored,
    }
    if fault == "package" and directory.name == "beta":
        package.update(Incomplete=True, Error={"Err": "simulated package error"})
    return package


def _dst_cli(args: list[str], fault: str = "") -> tuple[int, str, str]:
    def simulate(argv: list[str], *, cwd: str, env: dict[str, str], **options: Any):
        assert argv[:2] == ["go", "list"] and "-e" in argv and options["timeout"] > 0
        assert env["GOFLAGS"] == "" and env["GOENV"] == "off"
        directory = Path(cwd) / argv[-1]
        tags = argv[argv.index("-tags") + 1].split(",") if "-tags" in argv else []
        if fault == "process":
            return subprocess.CompletedProcess(argv, 1, "", "simulated go failure")
        if fault == "malformed" and directory.name == "beta":
            return subprocess.CompletedProcess(argv, 0, '{"Dir":', "")
        package = _dst_package(directory, env, tags, fault)
        return subprocess.CompletedProcess(argv, 0, json.dumps(package), "")

    output, errors = StringIO(), StringIO()
    with patch.object(subprocess, "run", side_effect=simulate), redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_args(root: Path, config: tuple[str, str, str, str], required: Sequence[str]) -> list[str]:
    goos, goarch, cgo, tags = config
    args = ["--root", str(root), "--goos", goos, "--goarch", goarch, "--cgo", cgo, "--tags", tags]
    for name in required:
        args.extend(("--required", name))
    return args


def _dst_faults(args: list[str]) -> None:
    for fault in ("package", "process", "malformed"):
        code, text, errors = _dst_cli([*args, "--strict", "--json"], fault)
        report = json.loads(text)
        assert code == 1 and not errors and not report["ok"] and report["errors"]
        assert report["missing"] == ["beta/absent.go"]
        if fault == "package":
            assert report["excluded"] == ["beta/platform.go"]
            assert "simulated package error" in report["errors"][0]
        elif fault == "process":
            assert sorted(report["unverified"] + report["missing"]) == list(_DST_FILES)
            assert not report["included"] and not report["excluded"]
        else:
            assert report["unverified"] == ["beta/common.go", "beta/platform.go"]
            assert "alpha/common.go" in report["included"] and not report["excluded"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="go-inputs-dst-", dir=root) as raw:
        repo = Path(raw)
        existing = [name for name in _DST_FILES if name != "beta/absent.go"]
        for name in existing:
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"package {path.parent.name}\n", encoding="utf-8")
        config = ("linux", "amd64", "1", "extra,feature")
        good = [name for name in existing if name != "beta/platform.go"]
        code, text, errors = _dst_cli([*_dst_args(repo, config, good), "--strict", "--json"])
        report = json.loads(text)
        assert code == 0 and not errors and report["ok"] and report["included"] == good
        args = _dst_args(repo, config, _DST_FILES)
        code, text, errors = _dst_cli([*args, "--json"])
        report = json.loads(text)
        assert code == 0 and not errors and not report["ok"] and text == canon(report) + "\n"
        assert report["included"] == good and report["excluded"] == ["beta/platform.go"]
        assert report["missing"] == ["beta/absent.go"] and not report["errors"]
        out = repo / "nested" / "report.json"
        reverse = _dst_args(repo, config, _DST_FILES[::-1])
        code, repeated, errors = _dst_cli([*reverse, "--strict", "--json", "--out", str(out)])
        assert code == 1 and not errors and repeated == text == out.read_text(encoding="utf-8")
        code, plain, errors = _dst_cli([*args, "--strict"])
        assert code == 1 and not errors and "excluded: beta/platform.go" in plain
        windows = _dst_args(repo, ("windows", "arm64", "0", ""), existing)
        code, text, errors = _dst_cli([*windows, "--json"])
        report = json.loads(text)
        assert code == 0 and not errors and not report["ok"]
        assert report["included"] == ["alpha/common.go", "beta/common.go", "beta/platform.go"]
        assert report["excluded"] == ["alpha/cgo.go", "alpha/feature.go", "alpha/platform.go"]
        _dst_faults(args)
        code, text, errors = _dst_cli(["--help"])
        assert code == 0 and not errors and "--required" in text
        code, text, errors = _dst_cli(_dst_args(repo, config, ("alpha/input_test.go",)))
        assert code == 2 and not text and "error:" in errors


if __name__ == "__main__":
    raise SystemExit(main())
