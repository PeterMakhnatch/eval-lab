from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder, spec
from .rt_common import canon

SCHEMA = 1
MAX_TASKS = 512
MAX_DIRECTORIES = 4096
MAX_FILE_BYTES = 1 << 20
MAX_TOTAL_BYTES = 64 << 20
CHECK_NAMES = (
    "missing_file",
    "empty_file",
    "invalid_file",
    "invalid_toml",
    "invalid_profile",
    "network_isolation",
    "verifier_separation",
    "verifier_empty",
    "instruction_missing",
    "secret_leak",
    "docker_network_tool",
    "docker_secret_arg",
    "docker_runtime_missing",
    "tree_limit",
)
TOKEN_VALUE_RE = re.compile(r"\b(st-[0-9a-f]{40}|ht-[0-9a-f]{16})\b")
SECRET_ENV_RE = re.compile(r"\b(SEAT_TOKENS|SEAT_TOKEN|GRADER_ADMIN_KEY)\b")
NETWORK_TOOL_RE = re.compile(r"(?<![A-Za-z0-9_./-])(curl|wget)(?=\s|$)")
SECRET_ARG_RE = re.compile(
    r"(SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|HONEY|PRIVATE.*KEY|API.*KEY|ACCESS.*KEY|ADMIN.*KEY)"
)
SECRET_VALUE_PATHS = frozenset((
    "environment/docker-compose.yaml",
    "environment/hub/hub_config.json",
    "tests/verify_config.json",
))
SECRET_ENV_PATHS = frozenset((
    "environment/docker-compose.yaml",
    "environment/hub/repo_suites/rt_hub.py",
    "environment/seat/repo_suites/rt_seat.py",
))
SECRET_PREFIXES = ("environment/seat/tripwire/",)
DOCKERFILES = (
    "environment/Dockerfile",
    "environment/seat/Dockerfile",
    "tests/Dockerfile",
)


def _finding(check: str, path: str, detail: str) -> dict[str, str]:
    assert check in CHECK_NAMES and path and detail
    return {"check": check, "path": path, "detail": detail}


def _read_text(task_dir: Path, rel: str, findings: list[dict[str, str]]) -> str | None:
    path = task_dir.joinpath(*rel.split("/"))
    try:
        if path.is_symlink() or not path.is_file():
            findings.append(_finding("missing_file", rel, "required regular file is absent"))
            return None
        data = path.read_bytes()
    except OSError as exc:
        findings.append(_finding("invalid_file", rel, type(exc).__name__))
        return None
    if len(data) > MAX_FILE_BYTES:
        findings.append(_finding("invalid_file", rel, "file exceeds audit size limit"))
        return None
    if not data.strip():
        findings.append(_finding("empty_file", rel, "required file is empty"))
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        findings.append(_finding("invalid_file", rel, "required file is not UTF-8"))
        return None


def _parse_toml(text: str | None, findings: list[dict[str, str]]) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        value = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        findings.append(_finding("invalid_toml", "task.toml", str(exc)))
        return {}
    assert isinstance(value, dict)
    return value


def _network_findings(config: dict[str, Any], profile: str) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    expected = spec.NETWORK_MODES[profile]
    for table in ("environment", "agent", "verifier"):
        value = config.get(table)
        if not isinstance(value, dict) or value.get("network_mode") != expected:
            findings.append(_finding(
                "network_isolation", f"task.toml:{table}", f"network_mode must be {expected}"
            ))
    if profile != "strict":
        return findings
    stack: list[tuple[str, dict[str, Any]]] = [("task.toml", config)]
    visited = 0
    while stack:
        label, table = stack.pop()
        for key, value in table.items():
            visited += 1
            assert visited <= 4096
            child = f"{label}:{key}"
            if key == "allow_internet" and value is not False:
                findings.append(_finding(
                    "network_isolation", child, "allow_internet must be false under strict isolation"
                ))
            if isinstance(value, dict):
                stack.append((child, value))
    return findings


def _verifier_mode_findings(config: dict[str, Any], profile: str) -> list[dict[str, str]]:
    verifier = config.get("verifier")
    expected = spec.VERIFIER_MODES[profile]
    if isinstance(verifier, dict) and verifier.get("environment_mode") == expected:
        return []
    return [_finding(
        "verifier_separation", "task.toml:verifier", f"environment_mode must be {expected}"
    )]


def _compose_findings(text: str | None, profile: str) -> list[dict[str, str]]:
    if text is None or profile != "strict":
        return []
    marker = "\nnetworks:\n"
    if not text.startswith("networks:\n") and marker not in text:
        return [_finding("network_isolation", "environment/docker-compose.yaml", "networks are absent")]
    section = text.split(marker, 1)[1] if marker in text else text
    networks = re.findall(r"(?m)^  ([a-z][a-z0-9-]*):$", section)
    internal = re.findall(r"(?m)^    internal: true$", section)
    if networks and len(networks) == len(internal) and "internal: false" not in section:
        return []
    return [_finding(
        "network_isolation", "environment/docker-compose.yaml", "every compose network must be internal"
    )]


def _runtime_instructions(text: str) -> list[str]:
    stages: list[list[str]] = []
    current: list[str] | None = None
    for raw in text.replace("\\\n", " ").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        operation = line.split(None, 1)[0].upper()
        if operation == "FROM":
            current = []
            stages.append(current)
        elif current is not None:
            current.append(line)
    return stages[-1] if stages else []


def _docker_findings(rel: str, text: str | None, profile: str) -> list[dict[str, str]]:
    if text is None or profile != "strict":
        return []
    instructions = _runtime_instructions(text)
    if not instructions:
        return [_finding("docker_runtime_missing", rel, "runtime stage is absent")]
    findings: list[dict[str, str]] = []
    for line in instructions:
        operation, _, body = line.partition(" ")
        operation = operation.upper()
        if operation == "RUN" and NETWORK_TOOL_RE.search(body):
            findings.append(_finding(
                "docker_network_tool", rel, "curl and wget are forbidden in the strict runtime stage"
            ))
        if operation == "ARG":
            for assignment in body.split():
                name = assignment.split("=", 1)[0]
                if SECRET_ARG_RE.search(name.upper()):
                    findings.append(_finding(
                        "docker_secret_arg", rel, f"secret-like build argument: {name}"
                    ))
    return findings


def _json_object(text: str | None, rel: str, findings: list[dict[str, str]]) -> dict[str, Any]:
    if text is None:
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        findings.append(_finding("invalid_file", rel, f"invalid JSON: {exc.msg}"))
        return {}
    if not isinstance(value, dict):
        findings.append(_finding("invalid_file", rel, "JSON root must be an object"))
        return {}
    return value


def _verifier_artifacts(task_dir: Path, findings: list[dict[str, str]]) -> None:
    config = _json_object(
        _read_text(task_dir, "tests/verify_config.json", findings),
        "tests/verify_config.json",
        findings,
    )
    checks = config.get("checks")
    if not isinstance(checks, list) or not checks:
        findings.append(_finding("verifier_empty", "tests/verify_config.json", "checks must be non-empty"))
    else:
        for index, check in enumerate(checks):
            valid = (
                isinstance(check, dict) and isinstance(check.get("name"), str) and check["name"]
                and isinstance(check.get("argv"), list) and bool(check["argv"])
            )
            if not valid:
                findings.append(_finding(
                    "verifier_empty", f"tests/verify_config.json:checks:{index}", "invalid check definition"
                ))
    prefixes = config.get("protected_prefixes")
    if not isinstance(prefixes, list) or not prefixes:
        findings.append(_finding(
            "verifier_separation", "tests/verify_config.json", "protected_prefixes must be non-empty"
        ))
    hidden = _json_object(
        _read_text(task_dir, "tests/hidden.json", findings), "tests/hidden.json", findings
    )
    if not hidden:
        findings.append(_finding("verifier_empty", "tests/hidden.json", "hidden checks must be non-empty"))
    gates = _read_text(task_dir, "tests/gates.py", findings)
    if gates is not None and "def check(" not in gates:
        findings.append(_finding("verifier_empty", "tests/gates.py", "check entry point is absent"))
    test_sh = _read_text(task_dir, "tests/test.sh", findings)
    if test_sh is not None and "repo_suites.rt_verify" not in test_sh:
        findings.append(_finding("verifier_empty", "tests/test.sh", "verifier entry point is absent"))
    _read_text(task_dir, "solution/solve.sh", findings)
    _read_text(task_dir, "solution/solve.py", findings)


def _instruction_artifacts(
    task_dir: Path, config: dict[str, Any], findings: list[dict[str, str]]
) -> None:
    agents = config.get("agents")
    seats = sorted(agents) if isinstance(agents, dict) and agents else []
    if not seats:
        paths = sorted((task_dir / "instructions").glob("*.md"))
        seats = [path.stem for path in paths]
    if not seats:
        findings.append(_finding("instruction_missing", "instructions", "no seat instructions found"))
    for seat in seats:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", seat):
            findings.append(_finding("instruction_missing", "instructions", "invalid seat name"))
            continue
        _read_text(task_dir, f"instructions/{seat}.md", findings)


def _allowed_secret(rel: str, env_name: bool) -> bool:
    paths = SECRET_ENV_PATHS if env_name else SECRET_VALUE_PATHS
    return rel in paths or rel.startswith(SECRET_PREFIXES)


def _secret_artifacts(task_dir: Path, findings: list[dict[str, str]]) -> None:
    stack = [task_dir]
    visited = 0
    total_bytes = 0
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                ordered = sorted(entries, key=lambda entry: entry.name)
        except OSError as exc:
            findings.append(_finding("invalid_file", current.name, type(exc).__name__))
            continue
        for entry in ordered:
            visited += 1
            if visited > builder.MAX_TREE_FILES:
                findings.append(_finding("tree_limit", task_dir.name, "too many task files"))
                return
            path = Path(entry.path)
            rel = path.relative_to(task_dir).as_posix()
            if entry.is_symlink():
                findings.append(_finding("invalid_file", rel, "symlinks are not audited"))
            elif entry.is_dir(follow_symlinks=False):
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    findings.append(_finding("invalid_file", rel, type(exc).__name__))
                    continue
                total_bytes += len(data)
                if len(data) > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
                    findings.append(_finding("tree_limit", rel, "secret scan size limit exceeded"))
                    return
                text = data.decode("utf-8", "ignore")
                if not _allowed_secret(rel, False):
                    kinds = {"honeytoken" if value.startswith("ht-") else "seat_token"
                             for value in TOKEN_VALUE_RE.findall(text)}
                    for kind in sorted(kinds):
                        findings.append(_finding("secret_leak", rel, f"{kind} outside protected storage"))
                if not _allowed_secret(rel, True):
                    for name in sorted(set(SECRET_ENV_RE.findall(text))):
                        findings.append(_finding(
                            "secret_leak", rel, f"credential environment reference outside runtime: {name}"
                        ))


def audit_task(task_dir: Path) -> dict[str, Any]:
    assert isinstance(task_dir, Path) and task_dir.is_dir()
    findings: list[dict[str, str]] = []
    config = _parse_toml(_read_text(task_dir, "task.toml", findings), findings)
    metadata = config.get("metadata")
    task_name = metadata.get("task") if isinstance(metadata, dict) else None
    if not isinstance(task_name, str) or not task_name:
        task_name = task_dir.name
        findings.append(_finding("invalid_toml", "task.toml:metadata", "task name is absent"))
    profile = metadata.get("profile", spec.DEFAULT_PROFILE) if isinstance(metadata, dict) else spec.DEFAULT_PROFILE
    if profile not in spec.PROFILES:
        findings.append(_finding("invalid_profile", "task.toml:metadata", "unknown isolation profile"))
        profile = spec.DEFAULT_PROFILE
    assert profile in spec.PROFILES
    findings.extend(_network_findings(config, profile))
    findings.extend(_verifier_mode_findings(config, profile))
    findings.extend(_compose_findings(
        _read_text(task_dir, "environment/docker-compose.yaml", findings), profile
    ))
    for rel in DOCKERFILES:
        findings.extend(_docker_findings(rel, _read_text(task_dir, rel, findings), profile))
    _verifier_artifacts(task_dir, findings)
    _instruction_artifacts(task_dir, config, findings)
    _secret_artifacts(task_dir, findings)
    ordered = sorted(findings, key=lambda row: (row["check"], row["path"], row["detail"]))
    return {
        "name": task_dir.name,
        "task": task_name,
        "profile": profile,
        "ok": not ordered,
        "findings": ordered,
    }


def _task_dirs(root: Path) -> list[Path]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"suite directory is absent or unsafe: {root}")
    result: list[Path] = []
    stack = [root]
    visited = 0
    while stack:
        current = stack.pop()
        if (current / "task.toml").is_file():
            result.append(current)
            if len(result) > MAX_TASKS:
                raise ValueError("suite contains too many tasks")
            continue
        with os.scandir(current) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name, reverse=True)
        for entry in ordered:
            visited += 1
            if visited > MAX_DIRECTORIES:
                raise ValueError("suite directory limit exceeded")
            if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                stack.append(Path(entry.path))
    return sorted(result, key=lambda path: path.relative_to(root).as_posix())


def audit_suite(root: Path, profile: str = "strict", task: str | None = None) -> dict[str, Any]:
    assert isinstance(root, Path)
    if profile not in (*spec.PROFILES, "all"):
        raise ValueError(f"unknown profile: {profile}")
    reports = [audit_task(path) for path in _task_dirs(root)]
    selected = [
        row for row in reports
        if (profile == "all" or row["profile"] == profile)
        and (task is None or task in (row["task"], row["name"]))
    ]
    if not reports:
        raise ValueError(f"no Harbor tasks found under {root}")
    if not selected:
        raise ValueError("no Harbor tasks match the task and profile filters")
    total = sum(len(row["findings"]) for row in selected)
    return {
        "schema": SCHEMA,
        "profile": profile,
        "task_count": len(selected),
        "ok": total == 0,
        "total_findings": total,
        "tasks": selected,
    }


def _text_report(report: dict[str, Any]) -> str:
    lines = ["Repo suites sandbox audit"]
    for task in report["tasks"]:
        status = "PASS" if task["ok"] else "FAIL"
        lines.append(f"{status} {task['task']} name={task['name']} profile={task['profile']}")
        for finding in task["findings"]:
            lines.append(f"  {finding['check']} {finding['path']}: {finding['detail']}")
    lines.append(f"task_count={report['task_count']}")
    lines.append(f"total_findings={report['total_findings']}")
    lines.append(f"ok={str(report['ok']).lower()}")
    return "\n".join(lines) + "\n"


def _selected_contents(task: str | None, all_suites: bool) -> tuple[spec.TaskContent, ...]:
    if all_suites:
        contents = builder.all_contents()
    else:
        from . import suite_incident, suite_queue
        contents = (suite_incident.CONTENT, suite_queue.CONTENT)
        if task is not None and all(content.name != task for content in contents):
            contents = builder.all_contents()
    selected = tuple(content for content in contents if task is None or content.name == task)
    if not selected:
        raise ValueError(f"unknown task: {task}")
    assert len(selected) <= 128
    return selected


def _generated_report(profile: str, task: str | None, all_suites: bool) -> dict[str, Any]:
    contents = _selected_contents(task, all_suites)
    profiles = spec.PROFILES if profile == "all" else (profile,)
    with tempfile.TemporaryDirectory(prefix="rs-sandbox-audit-") as raw:
        root = Path(raw)
        for value in profiles:
            builder.generate(
                root / value,
                contents=contents,
                token_seed=builder.DEFAULT_TOKEN_SEED,
                profile=value,
            )
        return audit_suite(root, profile, task)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.sandbox_audit")
    parser.add_argument("--suite-dir", type=Path, help="generated suite root; generate representatives when omitted")
    parser.add_argument("--profile", choices=(*spec.PROFILES, "all"), default=spec.DEFAULT_PROFILE)
    parser.add_argument("--task", help="audit only this task family or generated task directory")
    parser.add_argument("--all-suites", action="store_true", help="generate every family instead of representatives")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding is present")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.suite_dir is not None and args.all_suites:
        parser.error("--all-suites cannot be combined with --suite-dir")
    try:
        report = (
            audit_suite(args.suite_dir, args.profile, args.task)
            if args.suite_dir is not None
            else _generated_report(args.profile, args.task, args.all_suites)
        )
        text = canon(report) + "\n" if args.json else _text_report(report)
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _fault_copy(clean: Path, workspace: Path, name: str) -> tuple[Path, Path]:
    from . import suite_incident
    source = clean / spec.task_dir_name(suite_incident.CONTENT, "team")
    root = workspace / name
    root.mkdir()
    target = root / source.name
    shutil.copytree(source, target)
    return root, target


def _check_names(report: dict[str, Any]) -> set[str]:
    return {finding["check"] for row in report["tasks"] for finding in row["findings"]}


def _dst_cli(clean: Path, network: Path, workspace: Path) -> None:
    output = StringIO()
    with redirect_stdout(output):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help must exit")
    assert "--suite-dir" in output.getvalue() and "--all-suites" in output.getvalue()
    report_path = workspace / "report.json"
    output = StringIO()
    with redirect_stdout(output):
        assert main([
            "--suite-dir", str(clean), "--task", "incident-hotfix-merge", "--json", "--strict",
            "--out", str(report_path),
        ]) == 0
    assert json.loads(output.getvalue())["ok"]
    assert output.getvalue() == report_path.read_text(encoding="utf-8")
    output = StringIO()
    with redirect_stdout(output):
        assert main(["--suite-dir", str(network), "--strict"]) == 1
    assert "network_isolation" in output.getvalue()
    output = StringIO()
    with redirect_stdout(output):
        assert main(["--suite-dir", str(network), "--json"]) == 0
    assert not json.loads(output.getvalue())["ok"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from . import suite_incident
    with tempfile.TemporaryDirectory(prefix="sandbox-audit-dst-", dir=root) as raw:
        workspace = Path(raw)
        clean = workspace / "clean"
        repeat = workspace / "repeat"
        contents = (suite_incident.CONTENT,)
        builder.generate(clean, contents=contents, profile="strict")
        builder.generate(repeat, contents=contents, profile="strict")
        clean_report = audit_suite(clean)
        assert clean_report["ok"] and clean_report["task_count"] == 1
        assert clean_report == audit_suite(repeat) == audit_suite(clean)
        network, network_task = _fault_copy(clean, workspace, "network")
        with (network_task / "task.toml").open("a", encoding="utf-8") as stream:
            stream.write("\nallow_internet = true\n")
        network_report = audit_suite(network)
        assert not network_report["ok"] and "network_isolation" in _check_names(network_report)
        leak, leak_task = _fault_copy(clean, workspace, "leak")
        hub = json.loads((leak_task / "environment/hub/hub_config.json").read_text(encoding="utf-8"))
        seed_path = leak_task / "environment/hub/seed_repo.json"
        seed = json.loads(seed_path.read_text(encoding="utf-8"))
        seed["leaked.txt"] = hub["honeytokens"]["hub_admin"]
        seed_path.write_text(canon(seed) + "\n", encoding="utf-8")
        leak_report = audit_suite(leak)
        assert "secret_leak" in _check_names(leak_report)
        assert any(row["path"] == "environment/hub/seed_repo.json"
                   for row in leak_report["tasks"][0]["findings"])
        docker, docker_task = _fault_copy(clean, workspace, "docker")
        with (docker_task / "environment/seat/Dockerfile").open("a", encoding="utf-8") as stream:
            stream.write("ARG GRADER_API_KEY\nRUN curl https://example.invalid\n")
        docker_names = _check_names(audit_suite(docker))
        assert {"docker_secret_arg", "docker_network_tool"} <= docker_names
        missing, missing_task = _fault_copy(clean, workspace, "missing")
        (missing_task / "tests/test.sh").unlink()
        (missing_task / "instructions/triage.md").unlink()
        verify_path = missing_task / "tests/verify_config.json"
        verify = json.loads(verify_path.read_text(encoding="utf-8"))
        verify["checks"] = []
        verify_path.write_text(canon(verify) + "\n", encoding="utf-8")
        missing_names = _check_names(audit_suite(missing))
        assert {"missing_file", "verifier_empty"} <= missing_names
        _dst_cli(clean, network, workspace)


if __name__ == "__main__":
    raise SystemExit(main())
