from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import os
import random
import re
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from .rt_common import canon

MAX_MODEL_BYTES = 8 << 20
_MAX_ITEMS = 8192
_MAX_PATH_CHARS = 4096
_NAME = re.compile(r"[A-Za-z0-9._-]{1,256}")
_INVALID_PATH_CHAR = re.compile(r"[\x00\ud800-\udfff]")
FileInput = tuple[str, str, str, str]


def _model_object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > _MAX_ITEMS:
        raise ValueError(f"{label} must be an object with at most {_MAX_ITEMS} entries")
    return value


def _name(value: object) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError("invalid Compose service or resource name")
    return value


def _reference_source(reference: object) -> str:
    if isinstance(reference, dict):
        reference = reference.get("source")
    return _name(reference)


def _resource_file(model: dict[str, Any], kind: str, source: str) -> str | None:
    resources = _model_object(model.get(f"{kind}s", {}), f"{kind}s")
    if source not in resources:
        raise ValueError(f"undefined {kind}: {source}")
    resource = _model_object(resources[source], f"{kind} {source}")
    external = resource.get("external", False)
    declarations = [key for key in ("file", "content", "environment") if key in resource]
    if external is True and not declarations:
        return None
    if external is not False or len(declarations) != 1:
        raise ValueError(f"{kind} {source} must have exactly one source")
    key = declarations[0]
    value = resource[key]
    if not isinstance(value, str) or (key != "content" and not value):
        raise ValueError(f"{kind} {source} has an invalid {key}")
    if key != "file":
        return None
    if len(value) > _MAX_PATH_CHARS or _INVALID_PATH_CHAR.search(value):
        raise ValueError(f"{kind} {source} has an invalid file path")
    return value


def _reference_groups(service: dict[str, Any]) -> tuple[tuple[str, object], ...]:
    build = service.get("build", {})
    build_secrets = [] if isinstance(build, str) else _model_object(build, "service build").get("secrets", [])
    return (
        ("config", service.get("configs", [])),
        ("secret", service.get("secrets", [])),
        ("secret", build_secrets),
    )


def _file_inputs(model: object, project_dir: Path) -> tuple[int, list[FileInput]]:
    root = _model_object(model, "Compose model")
    services = _model_object(root.get("services"), "services")
    owners: dict[tuple[str, str], set[str]] = {}
    reference_count = 0
    for service_name, service in services.items():
        name = _name(service_name)
        for kind, references in _reference_groups(_model_object(service, f"service {name}")):
            if not isinstance(references, list) or reference_count + len(references) > _MAX_ITEMS:
                raise ValueError(f"expected a service {kind} list; at most {_MAX_ITEMS} references per model")
            reference_count += len(references)
            for reference in references:
                owners.setdefault((kind, _reference_source(reference)), set()).add(name)
    directory = str(project_dir.absolute())
    inputs: list[FileInput] = []
    for (kind, source), names in owners.items():
        path = _resource_file(root, kind, source)
        if path is not None:
            host_path = os.path.join(directory, path)
            inputs.extend((name, kind, source, host_path) for name in names)
    inputs.sort()
    return len(services), inputs


def _file_status(path: str) -> str | None:
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return "not-regular"
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "not-regular"
        finally:
            os.close(fd)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    return None


def _report_inputs(services_checked: int, inputs: list[FileInput]) -> dict[str, Any]:
    assert 0 <= services_checked <= _MAX_ITEMS
    assert len(inputs) <= _MAX_ITEMS
    statuses: dict[str, str | None] = {}
    findings = []
    for service, kind, source, path in inputs:
        if path not in statuses:
            statuses[path] = _file_status(path)
        status = statuses[path]
        if status is not None:
            findings.append({"service": service, "kind": kind, "source": source, "path": path, "status": status})
    return {"ok": not findings, "services_checked": services_checked, "findings": findings}


def build_report(model: object, project_dir: Path) -> dict[str, Any]:
    return _report_inputs(*_file_inputs(model, project_dir))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_file_input_check",
        description="Check file-backed Compose configs and secrets for each consuming service. "
        "Follow symlinks and check access as the current process without reading the file contents.",
    )
    parser.add_argument("--compose", type=Path, required=True, metavar="JSON",
                        help="resolved model from docker compose config --format json")
    parser.add_argument("--project-directory", type=Path, metavar="DIR",
                        help="base for relative file paths (default: directory containing JSON)")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any input fails the check")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, metavar="FILE", help="write the report here instead of stdout")
    return parser


def _load_model(path: Path) -> object:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("--compose must name a regular JSON file")
        data = stream.read(MAX_MODEL_BYTES + 1)
    if len(data) > MAX_MODEL_BYTES:
        raise ValueError(f"Compose model exceeds {MAX_MODEL_BYTES} bytes")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("invalid Compose JSON; use docker compose config --format json") from None


def _format_text(report: dict[str, Any]) -> str:
    findings = report["findings"]
    lines = [f"Checked {report['services_checked']} service(s); {len(findings)} file input finding(s)."]
    for row in findings:
        lines.append(f"{row['service']}: {row['kind']} {row['source']}: {row['status']} {json.dumps(row['path'])}")
    return "\n".join(lines)


def _write_report(out: Path, text: str, model_path: Path, inputs: list[FileInput]) -> None:
    destination = os.path.realpath(out)
    if destination == os.path.realpath(model_path) or any(
        os.path.realpath(path) == destination for path in {item[3] for item in inputs}
    ):
        raise ValueError("--out must not replace the Compose model or a referenced file")
    if out.exists() and not out.is_file():
        raise ValueError("--out cannot replace a non-regular file")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as temporary:
        staged = Path(temporary, "report")
        staged.write_text(text, encoding="utf-8")
        staged.replace(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        model = _load_model(args.compose)
        services, inputs = _file_inputs(model, args.project_directory or args.compose.parent)
        report = _report_inputs(services, inputs)
        text = (canon(report) if args.json else _format_text(report)) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            _write_report(args.out, text, args.compose, inputs)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_finding(service: str, kind: str, source: str, path: Path, status: str) -> dict[str, str]:
    return {"service": service, "kind": kind, "source": source, "path": str(path), "status": status}


def _dst_expect(model: object, project: Path, count: int, findings: list[dict[str, str]]) -> None:
    report = build_report(model, project)
    findings.sort(key=lambda item: (item["service"], item["kind"], item["source"]))
    assert report == {"ok": not findings, "services_checked": count, "findings": findings}


def _dst_happy(project: Path) -> None:
    (project / "present").write_text("payload", encoding="utf-8")
    (project / "link").symlink_to("present")
    absolute = project.parent / "absolute"
    absolute.write_text("payload", encoding="utf-8")
    model = {
        "services": {
            "app": {
                "configs": [{"source": "config", "target": "/not-a-host-file"}, "inline", "external"],
                "secrets": ["env", "alias"],
                "build": {"secrets": [{"source": "absolute", "target": "build-id"}]},
            },
            "empty": {},
        },
        "configs": {
            "config": {"file": "present"},
            "inline": {"content": "payload"},
            "external": {"external": True},
            "unused": {"file": "absent"},
        },
        "secrets": {
            "env": {"environment": "UNSET_FOR_DST"},
            "alias": {"file": "link"},
            "absolute": {"file": str(absolute)},
        },
    }
    _dst_expect(model, project, 2, [])


def _dst_mixed_model(project: Path) -> dict[str, object]:
    (project / "directory").mkdir()
    os.mkfifo(project / "fifo")
    (project / "denied").write_text("payload", encoding="utf-8")
    (project / "io_error").write_text("payload", encoding="utf-8")
    return {
        "services": {
            "zeta": {"configs": ["shared"], "secrets": ["pipe"]},
            "idle": {},
            "alpha": {
                "configs": ["shared", {"source": "same_name", "target": "/config"}, "shared"],
                "secrets": ["same_name", "denied"],
                "build": {"secrets": ["denied", {"source": "build_only", "target": "present"}, "io_error"]},
            },
        },
        "configs": {"same_name": {"file": "directory"}, "shared": {"file": "missing"}},
        "secrets": {
            "same_name": {"file": "missing"},
            "pipe": {"file": "fifo"},
            "denied": {"file": "denied"},
            "io_error": {"file": "io_error"},
            "build_only": {"file": "absent-build"},
        },
    }


def _dst_mixed(project: Path) -> None:
    model = _dst_mixed_model(project)
    real_open = os.open

    def fault_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        candidate = Path(os.fsdecode(path))
        assert candidate not in (project / "fifo", project / "directory")
        if candidate == project / "denied":
            raise PermissionError(errno.EACCES, "denied")
        if candidate == project / "io_error":
            raise OSError(errno.EIO, "read failure")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    expected = [
        _dst_finding("zeta", "config", "shared", project / "missing", "missing"),
        _dst_finding("zeta", "secret", "pipe", project / "fifo", "not-regular"),
        _dst_finding("alpha", "config", "shared", project / "missing", "missing"),
        _dst_finding("alpha", "config", "same_name", project / "directory", "not-regular"),
        _dst_finding("alpha", "secret", "same_name", project / "missing", "missing"),
        _dst_finding("alpha", "secret", "denied", project / "denied", "unreadable"),
        _dst_finding("alpha", "secret", "io_error", project / "io_error", "unreadable"),
        _dst_finding("alpha", "secret", "build_only", project / "absent-build", "missing"),
    ]
    with patch.object(os, "open", side_effect=fault_open):
        _dst_expect(model, project, 3, expected)


def _dst_mutation(project: Path, seed: int) -> None:
    rng = random.Random(seed)
    sources = [f"key-{index}" for index in range(6)]
    paths = [project / f"seed-{seed}-{index}" for index in range(len(sources))]
    definitions = {source: {"file": path.name} for source, path in zip(sources, paths, strict=True)}
    for _step in range(12):
        states: dict[str, str] = {}
        for source, path in zip(sources, paths, strict=True):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
            state = rng.choice(("missing", "present", "not-regular"))
            if state == "present":
                path.touch()
            elif state == "not-regular":
                path.mkdir()
            states[source] = state
        services: dict[str, object] = {}
        expected: list[dict[str, str]] = []
        for service in ("svc-z", "svc-a", "svc-m"):
            runtime = rng.choices(sources, k=5)
            build = rng.choices(sources, k=3)
            services[service] = {
                "secrets": [{"source": source, "target": "not-a-filename"} for source in runtime],
                "build": {"secrets": build},
            }
            for source, path in zip(sources, paths, strict=True):
                if source in runtime + build and states[source] != "present":
                    expected.append(_dst_finding(service, "secret", source, path, states[source]))
        _dst_expect({"services": services, "secrets": definitions}, project, len(services), expected)


def _dst_cli(args: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as error:
            assert isinstance(error.code, int)
            code = error.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli_contract(workspace: Path, project: Path) -> None:
    code, stdout, stderr = _dst_cli(["--help"])
    assert code == 0 and not stderr and "--compose" in stdout and "--project-directory" in stdout
    marker = "dst-private-payload-never-print"
    (workspace / "cli-file").write_text(marker, encoding="utf-8")
    model = {
        "services": {"svc": {"secrets": ["logical"], "configs": ["inline"]}},
        "secrets": {"logical": {"file": "cli-file"}},
        "configs": {"inline": {"content": marker}},
    }
    model_file = workspace / "resolved.json"
    model_file.write_text(json.dumps(model), encoding="utf-8")
    base = ["--compose", str(model_file)]
    code, stdout, stderr = _dst_cli([*base, "--json", "--strict"])
    assert code == 0 and not stderr and marker not in stdout
    assert json.loads(stdout) == build_report(model, workspace)
    alternate = [*base, "--project-directory", str(project)]
    expected = build_report(model, project)
    assert not expected["ok"]
    code, stdout, stderr = _dst_cli([*alternate, "--json"])
    assert code == 0 and not stderr and stdout == canon(expected) + "\n"
    code, stdout, stderr = _dst_cli([*alternate, "--strict"])
    assert code == 1 and not stderr and "svc: secret logical: missing" in stdout and marker not in stdout
    result_file = workspace / "report.json"
    code, stdout, stderr = _dst_cli([*alternate, "--strict", "--json", "--out", str(result_file)])
    assert code == 1 and not stdout and not stderr
    content = result_file.read_text(encoding="utf-8")
    assert marker not in content and content == canon(expected) + "\n"
    invalid_models = (
        {"services": {"svc": {"configs": ["missing-definition"]}}},
        {"services": {"svc": {"secrets": ["invalid"]}}, "secrets": {"invalid": [marker]}},
        {"services": {"svc": {"secrets": [{"target": marker}]}}},
    )
    for invalid in invalid_models:
        model_file.write_text(json.dumps(invalid), encoding="utf-8")
        code, stdout, stderr = _dst_cli([*base, "--json"])
        assert code == 2 and not stdout and marker not in stderr
    model_file.write_text(f'{{"payload":"{marker}",}}', encoding="utf-8")
    code, stdout, stderr = _dst_cli(base)
    assert code == 2 and not stdout and marker not in stderr
    for args in ([], ["--compose", str(workspace / "missing.json")]):
        code, stdout, stderr = _dst_cli(args)
        assert code == 2 and not stdout and marker not in stderr


def _dst_output_aliases(root: Path) -> None:
    model_path, payload, missing = (root / name for name in ("model.json", "payload", "absent"))
    model = {"services": {"worker": {"secrets": ["used", "broken"]}},
             "secrets": {"used": {"file": "payload"}, "broken": {"file": "absent"}}}
    model_path.write_text(canon(model), encoding="utf-8")
    payload.write_bytes(b"not report data")
    alias = root / "alias"
    alias.symlink_to(payload)
    for out in (model_path, alias, missing):
        code, stdout, stderr = _dst_cli(["--compose", str(model_path), "--out", str(out)])
        assert code == 2 and not stdout and "--out" in stderr
    assert payload.read_bytes() == b"not report data" and not missing.exists()
    assert model_path.read_text(encoding="utf-8") == canon(model)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as directory:
        workspace = Path(directory).absolute()
        project = workspace / "project"
        project.mkdir()
        _dst_happy(project)
        _dst_mixed(project)
        for seed in (17, 382, 8019):
            _dst_mutation(project, seed)
        _dst_cli_contract(workspace, project)
        _dst_output_aliases(workspace)


if __name__ == "__main__":
    raise SystemExit(main())
