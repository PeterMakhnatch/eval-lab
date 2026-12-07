from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict
from unittest.mock import patch

from .rt_common import canon

MAX_CONTAINERS = 1024
MAX_ROW_BYTES = 32768
DOCKER_TIMEOUT = 10
PROJECT_LABEL = "com.docker.compose.project"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
INVENTORY_FORMAT = '[{{json .ID}},{{json .Names}},{{json (.Label "' + WORKING_DIR_LABEL + '")}}]'


class ContainerResult(TypedDict):
    id: str
    name: str
    working_dir: str
    status: Literal["owned", "foreign", "unknown"]


class Report(TypedDict):
    project: str
    project_directory: str
    ok: bool
    containers: list[ContainerResult]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_project_owner",
        description="Report whether containers with a Docker Compose project label belong to the expected directory.",
        epilog="Labels are compared in the caller's filesystem. This checks recorded paths, not host identity or a lock.",
        allow_abbrev=False,
    )
    parser.add_argument("--project", required=True, help="Docker Compose project name")
    directory = parser.add_mutually_exclusive_group(required=True)
    directory.add_argument("--project-directory", type=Path, help="actual Compose working directory")
    directory.add_argument("--task-dir", type=Path, help="generated task directory containing environment/")
    parser.add_argument("--strict", action="store_true", help="exit 1 for any foreign or unknown container")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _status(working_dir: str, expected: Path) -> Literal["owned", "foreign", "unknown"]:
    assert expected.is_absolute()
    path = Path(working_dir)
    if not path.is_absolute() or "\x00" in working_dir:
        return "unknown"
    try:
        try:
            resolved = path.resolve(strict=True)
        except FileNotFoundError:
            resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return "unknown"
    return "owned" if resolved == expected else "foreign"


def _inventory(project: str) -> bytes:
    assert re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project)
    argv = [
        "docker", "ps", "--all", "--no-trunc", "--filter", f"label={PROJECT_LABEL}={project}",
        "--last", str(MAX_CONTAINERS + 1), "--format", INVENTORY_FORMAT,
    ]
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=DOCKER_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Docker inventory timed out") from exc
    if done.returncode != 0:
        raise ValueError(f"Docker inventory failed (exit {done.returncode})")
    return done.stdout


def _decode_row(line: bytes, expected: Path) -> ContainerResult:
    if len(line) > MAX_ROW_BYTES:
        raise ValueError("Docker inventory row exceeds the size limit")
    try:
        row = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("malformed Docker inventory row") from exc
    match row:
        case [str(container_id), str(name), str(working_dir)] if re.fullmatch(r"[0-9a-f]{64}", container_id) and name:
            return {
                "id": container_id, "name": name, "working_dir": working_dir,
                "status": _status(working_dir, expected),
            }
    raise ValueError("malformed Docker inventory row")


def _decode_inventory(raw: bytes, expected: Path) -> list[ContainerResult]:
    if len(raw) > (MAX_CONTAINERS + 1) * (MAX_ROW_BYTES + 1):
        raise ValueError("Docker inventory exceeds the size limit")
    if not raw:
        return []
    if not raw.endswith(b"\n"):
        raise ValueError("incomplete Docker inventory")
    if raw.count(b"\n") > MAX_CONTAINERS:
        raise ValueError(f"Docker inventory exceeds {MAX_CONTAINERS} containers")
    rows = [_decode_row(line, expected) for line in BytesIO(raw)]
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("duplicate container ID in Docker inventory")
    rows.sort(key=lambda row: row["id"])
    return rows


def build_report(project_directory: Path, project: str) -> Report:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project):
        raise ValueError("expected a Docker Compose project name")
    expected = project_directory.resolve(strict=True)
    if not expected.is_dir():
        raise ValueError("expected a Compose project directory")
    rows = _decode_inventory(_inventory(project), expected)
    return {
        "project": project,
        "project_directory": str(expected),
        "ok": all(row["status"] == "owned" for row in rows),
        "containers": rows,
    }


def _text(report: Report) -> str:
    rows = report["containers"]
    assert len(rows) <= MAX_CONTAINERS
    lines = [
        f"project={report['project']} project_directory={json.dumps(report['project_directory'])} "
        f"containers={len(rows)} ok={report['ok']}"
    ]
    for row in rows:
        lines.append(
            f"{row['status']} {row['id']} name={json.dumps(row['name'])} "
            f"working_dir={json.dumps(row['working_dir'])}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        project_directory = args.project_directory if args.task_dir is None else args.task_dir / "environment"
        report = build_report(project_directory, args.project)
        text = canon(report) if args.json else _text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


class _DstContainer(NamedTuple):
    project: str
    running: bool
    number: int
    name: str
    working_dir: str

    def fields(self) -> tuple[str, str, str]:
        return f"{self.number:064x}", self.name, self.working_dir


class _DstDocker:
    def __init__(self) -> None:
        self.containers: list[_DstContainer] = []
        self.fault: str | bytes | None = None

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[:2] == ["docker", "ps"] and "--no-trunc" in argv and not kwargs.get("shell")
        label = argv[argv.index("--filter") + 1]
        prefix = "label=com.docker.compose.project="
        assert label.startswith(prefix)
        template = argv[argv.index("--format") + 1]
        assert template == '[{{json .ID}},{{json .Names}},{{json (.Label "com.docker.compose.project.working_dir")}}]'
        limit = int(argv[argv.index("--last") + 1])
        assert limit == MAX_CONTAINERS + 1 and len(self.containers) <= limit + 1
        if self.fault == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if self.fault == "missing":
            raise FileNotFoundError("docker")
        selected = [
            row for row in self.containers
            if row.project == label.removeprefix(prefix) and (row.running or "--all" in argv)
        ]
        raw = self.fault if isinstance(self.fault, bytes) else b"".join(
            (canon(row.fields()) + "\n").encode() for row in selected[:limit]
        )
        return subprocess.CompletedProcess(argv, int(self.fault == "nonzero"), raw)

    def cli(self, *args: str, calls: int = 1) -> tuple[int, str, str]:
        stdout, stderr = StringIO(), StringIO()
        with patch.object(subprocess, "run", side_effect=self.run) as probe, redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = main(args)
            except SystemExit as exc:
                assert isinstance(exc.code, int)
                code = exc.code
        assert probe.call_count == calls
        return code, stdout.getvalue(), stderr.getvalue()


def _dst_ownership(docker: _DstDocker, task: Path, alias: Path) -> None:
    directory = task / "environment"
    project = "trial"
    args = ("--project", project, "--task-dir", str(task))
    owned = _DstContainer(project, True, 9, "renamed-owner", str(directory))
    linked = _DstContainer(project, True, 4, "linked-owner", str(alias))
    foreign = _DstContainer(project, False, 2, "stopped", str(task.parent / "deleted checkout" / directory.name))
    absent = _DstContainer(project, True, 6, "missing-label", "")
    relative = _DstContainer(project, True, 5, "relative-label", directory.name)
    outsider = _DstContainer("trial-other", True, 1, "trial-main-1", foreign.working_dir)
    docker.containers = [outsider]
    code, raw, errors = docker.cli(*args, "--json", "--strict")
    expected = {"project": project, "project_directory": str(directory), "ok": True, "containers": []}
    assert (code, raw, errors) == (0, canon(expected) + "\n", "")
    docker.containers += [owned, linked]
    code, raw, errors = docker.cli("--project", project, "--project-directory", str(alias), "--json", "--strict")
    report = json.loads(raw)
    assert code == 0 and not errors and report["ok"] and report["project_directory"] == str(directory)
    assert [(row["name"], row["status"]) for row in report["containers"]] == [(linked.name, "owned"), (owned.name, "owned")]
    cases = [(foreign, "foreign"), (linked, "owned"), (relative, "unknown"), (absent, "unknown"), (owned, "owned")]
    expected_rows = [
        {"id": item.fields()[0], "name": item.name, "working_dir": item.working_dir, "status": status}
        for item, status in cases
    ]
    expected_json = canon({**expected, "ok": False, "containers": expected_rows}) + "\n"
    docker.containers += [foreign, absent, relative]
    rng = random.Random(31627)
    for _ in range(5):
        rng.shuffle(docker.containers)
        assert docker.cli(*args, "--json") == (0, expected_json, "")
    out = task.parent / "results" / "report.json"
    assert docker.cli(*args, "--json", "--strict", "--out", str(out)) == (1, expected_json, "")
    assert out.read_bytes() == expected_json.encode()
    code, text, errors = docker.cli(*args, "--strict", "--out", str(out))
    assert code == 1 and not errors and out.read_bytes() == text.encode()
    assert foreign.working_dir in text and str(directory) in text and outsider.name not in text
    for item, status in cases:
        assert any(line.startswith(status + " ") and item.name in line for line in text.splitlines())
    for item in (foreign, absent):
        docker.containers = [item]
        assert docker.cli(*args, "--strict")[0] == 1


def _dst_errors(docker: _DstDocker, directory: Path) -> None:
    out = directory / "failure.json"
    args = ("--project", "trial", "--project-directory", str(directory), "--json", "--out", str(out))
    code, text, errors = docker.cli("--help", calls=0)
    assert code == 0 and "--project-directory" in text and "--strict" in text and not errors
    for invalid in (
        (), ("--project", "trial"), (*args, "--task-dir", str(directory)),
        ("--project", "bad/project", "--project-directory", str(directory)),
        ("--project", "trial", "--project-directory", str(directory / "missing")),
    ):
        code, text, errors = docker.cli(*invalid, calls=0)
        assert code == 2 and not text and "error:" in errors
    row = _DstContainer("trial", True, 1, "main", str(directory))
    docker.containers = [row]
    valid = (canon(row.fields()) + "\n").encode()
    for fault in ("timeout", "missing", "nonzero", valid + b"[", valid[:-1], b"{}\n", b"\xff\n", valid * 2):
        docker.fault = fault
        code, text, errors = docker.cli(*args)
        assert code == 2 and not text and "error:" in errors and not out.exists()
    docker.fault = None
    docker.containers = [row._replace(number=n) for n in range(MAX_CONTAINERS + 1)]
    code, text, errors = docker.cli(*args)
    assert code == 2 and not text and "error:" in errors and not out.exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as workspace:
        tmp = Path(workspace).resolve()
        task = tmp / "active checkout"
        directory = task / "environment"
        directory.mkdir(parents=True)
        alias = tmp / "linked environment"
        alias.symlink_to(directory, target_is_directory=True)
        docker = _DstDocker()
        _dst_ownership(docker, task, alias)
        _dst_errors(docker, directory)


if __name__ == "__main__":
    raise SystemExit(main())
