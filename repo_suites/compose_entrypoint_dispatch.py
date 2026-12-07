from __future__ import annotations

import argparse
import io
import json
import os
import random
import shlex
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_CONFIG_FILES = 32
MAX_SERVICES = 64
MAX_JSON_BYTES = 16 << 20
MAX_ARGV = 4096
MAX_NAME = 255
COMPOSE_TIMEOUT_SECONDS = 60
CLEANUP_TIMEOUT_SECONDS = 30
DEFAULT_RUN_TIMEOUT_SECONDS = 900.0
MAX_RUN_TIMEOUT_SECONDS = 86400.0
SOURCES = ("compose", "image", "none", "unknown")
RUN_KEYS = frozenset({"exit_code", "marker", "timed_out"})
ROW_KEYS = frozenset({"service", "entrypoint_source", "command_argc", "entrypoint_run", "bypass_run"})


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected seconds") from exc
    if not 0 < value <= MAX_RUN_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(f"expected 0 < seconds <= {MAX_RUN_TIMEOUT_SECONDS:g}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_entrypoint_dispatch",
        description="Flag a Compose service whose entrypoint exits 0 without writing the verifier marker "
        "while the same command writes the marker when the entrypoint is bypassed.",
        epilog="Live mode runs docker compose run twice per service and mounts a fresh host directory "
        "over the marker's parent directory. Use --evidence to classify recorded probes offline.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "-f", "--file", "--compose", type=Path, action="append", dest="compose", metavar="FILE",
        help="local Compose file; repeat in merge order (base first)",
    )
    source.add_argument("--evidence", type=Path, metavar="JSON", help="recorded probe evidence (offline)")
    parser.add_argument("--service", action="append", default=[], metavar="NAME",
                        help="service that runs the verifier; repeat for several (live mode)")
    parser.add_argument("--marker", metavar="PATH",
                        help="absolute container path the verifier writes, e.g. /logs/verifier/reward.txt")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_RUN_TIMEOUT_SECONDS,
                        help="seconds allowed for each docker compose run (default 900)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every service wrote the marker")
    parser.add_argument("--out", type=Path, help="write the report to this path instead of stdout")
    return parser


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return result


def _parse_json(raw: bytes | str, label: str) -> object:
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError(f"{label}: input exceeds {MAX_JSON_BYTES} bytes")
    try:
        return json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{label}: invalid or excessively nested JSON ({exc})") from exc


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise ValueError(f"{path}: expected a regular JSON file")
    with path.open("rb") as stream:
        return _parse_json(stream.read(MAX_JSON_BYTES + 1), str(path))


def _name(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= MAX_NAME and not any(
        char.isspace() or not char.isprintable() for char in value
    )


def _marker(value: object) -> PurePosixPath:
    if not isinstance(value, str) or not _name(value):
        raise ValueError("marker must be an absolute container file path")
    path = PurePosixPath(value)
    if not path.is_absolute() or path.parent == PurePosixPath("/") or ".." in path.parts:
        raise ValueError("marker must be an absolute container file path below a directory")
    return path


def _run_record(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != RUN_KEYS:
        raise ValueError(f"{label}: expected keys {sorted(RUN_KEYS)}")
    code, marker, timed_out = value["exit_code"], value["marker"], value["timed_out"]
    if type(marker) is not bool or type(timed_out) is not bool:
        raise ValueError(f"{label}: marker and timed_out must be booleans")
    if timed_out:
        if code is not None or marker:
            raise ValueError(f"{label}: a timed out run has no exit code and no marker")
    elif type(code) is not int or not -128 <= code <= 255:
        raise ValueError(f"{label}: exit_code must be an integer from -128 to 255")
    return {"exit_code": code, "marker": marker, "timed_out": timed_out}


def _row(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != ROW_KEYS:
        raise ValueError(f"service probe: expected keys {sorted(ROW_KEYS)}")
    service, source, argc = value["service"], value["entrypoint_source"], value["command_argc"]
    if not _name(service):
        raise ValueError("service probe: invalid service name")
    if source not in SOURCES:
        raise ValueError(f"{service}: entrypoint_source must be one of {list(SOURCES)}")
    if (source == "unknown") != (argc is None):
        raise ValueError(f"{service}: command_argc is null exactly when the source is unknown")
    if argc is not None and (type(argc) is not int or not 0 <= argc <= MAX_ARGV):
        raise ValueError(f"{service}: command_argc must be an integer from 0 to {MAX_ARGV}")
    bypass = value["bypass_run"]
    return {
        "service": service, "entrypoint_source": source, "command_argc": argc,
        "entrypoint_run": _run_record(value["entrypoint_run"], f"{service} entrypoint_run"),
        "bypass_run": None if bypass is None else _run_record(bypass, f"{service} bypass_run"),
    }


def classify(row: dict[str, Any]) -> tuple[str, str]:
    entry, bypass = row["entrypoint_run"], row["bypass_run"]
    if entry["timed_out"]:
        return "unmeasured", "entrypoint_run_timed_out"
    if entry["marker"]:
        return "dispatched", "entrypoint_run_wrote_marker"
    if entry["exit_code"] != 0:
        return "entrypoint_failed", "entrypoint_run_exited_nonzero_without_marker"
    if row["entrypoint_source"] == "unknown":
        return "unmeasured", "command_unresolved"
    if row["entrypoint_source"] == "none":
        return "no_marker", "no_entrypoint_and_command_wrote_no_marker"
    if row["command_argc"] == 0:
        return "no_command", "entrypoint_has_no_command_to_bypass_to"
    if bypass is None:
        return "unmeasured", "bypass_run_missing"
    if bypass["timed_out"]:
        return "unmeasured", "bypass_run_timed_out"
    if bypass["marker"]:
        return "swallowed", "entrypoint_exited_zero_but_bypassed_command_wrote_marker"
    return "no_marker", "bypassed_command_wrote_no_marker"


def analyze(evidence: object) -> dict[str, Any]:
    if not isinstance(evidence, dict) or set(evidence) != {"schema", "marker", "services"}:
        raise ValueError("evidence: expected keys ['marker', 'schema', 'services']")
    if evidence["schema"] != SCHEMA:
        raise ValueError(f"evidence: unsupported schema {evidence['schema']!r}")
    marker = str(_marker(evidence["marker"]))
    services = evidence["services"]
    if not isinstance(services, list) or not 0 < len(services) <= MAX_SERVICES:
        raise ValueError(f"evidence: expected 1 to {MAX_SERVICES} service probes")
    rows = [_row(value) for value in services]
    if len({row["service"] for row in rows}) != len(rows):
        raise ValueError("evidence: duplicate service probe")
    for row in rows:
        row["status"], row["reason"] = classify(row)
    rows.sort(key=lambda row: row["service"])
    swallowed = sum(row["status"] == "swallowed" for row in rows)
    report = {
        "schema": SCHEMA, "marker": marker, "swallowed": swallowed,
        "ok": all(row["status"] == "dispatched" for row in rows), "services": rows,
    }
    assert swallowed <= len(rows) and (not report["ok"] or swallowed == 0)
    return report


def _compose_base(files: Sequence[Path]) -> list[str]:
    if not 1 <= len(files) <= MAX_CONFIG_FILES:
        raise ValueError(f"expected 1 to {MAX_CONFIG_FILES} Compose files in merge order")
    command = ["docker", "compose"]
    for path in files:
        if not path.is_file():
            raise ValueError(f"{path}: expected a regular Compose file")
        command.extend(("-f", str(path)))
    return command


def _render_compose(base: Sequence[str]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="compose-entrypoint-config-") as temp:
        config = Path(temp) / "config.json"
        try:
            proc = subprocess.run(
                [*base, "config", "--format", "json", "--output", str(config)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=COMPOSE_TIMEOUT_SECONDS, check=False,
            )
        except FileNotFoundError as exc:
            raise ValueError("-f needs Docker Compose; use --evidence for an offline check") from exc
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"docker compose config timed out after {COMPOSE_TIMEOUT_SECONDS} seconds") from exc
        if proc.returncode != 0:
            raise ValueError(f"docker compose config exited {proc.returncode}; run it with the same -f files")
        rendered = _read_json(config)
    if not isinstance(rendered, dict) or not isinstance(rendered.get("services"), dict):
        raise ValueError("docker compose config: expected a services object")
    return rendered


def _argv(value: object, label: str) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = shlex.split(value)
    if not isinstance(value, list) or len(value) > MAX_ARGV or not all(isinstance(arg, str) for arg in value):
        raise ValueError(f"{label}: expected a list of strings")
    return value


def _inspect_image(image: str) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=COMPOSE_TIMEOUT_SECONDS, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    records = _parse_json(proc.stdout, f"docker image inspect {image}")
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        return None
    config = records[0].get("Config")
    return config if isinstance(config, dict) else None


def _resolve(config: dict[str, Any], name: str) -> tuple[str, list[str] | None]:
    service = config["services"][name]
    entrypoint = _argv(service.get("entrypoint"), f"{name} entrypoint")
    command = _argv(service.get("command"), f"{name} command")
    if entrypoint:
        return "compose", command or []
    project = config.get("name")
    image = service.get("image") or (f"{project}-{name}" if _name(project) else None)
    inspected = _inspect_image(image) if _name(image) else None
    if inspected is None:
        return "unknown", None
    image_entrypoint = _argv(inspected.get("Entrypoint"), f"{image} Entrypoint")
    command = command if command is not None else _argv(inspected.get("Cmd"), f"{image} Cmd") or []
    return ("image" if image_entrypoint else "none"), command


def _cleanup(container: str) -> None:
    try:
        proc = subprocess.run(
            ["docker", "rm", "-f", container], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=CLEANUP_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"could not remove timed out container {container}; remove it by hand") from exc
    if proc.returncode != 0:
        raise ValueError(f"docker rm -f {container} exited {proc.returncode}; remove it by hand")


def _probe(base: Sequence[str], service: str, marker: PurePosixPath, bypass: Sequence[str],
           timeout: float) -> dict[str, Any]:
    container = f"entrypoint-dispatch-{service}-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="compose-entrypoint-", ignore_cleanup_errors=True) as temp:
        os.chmod(temp, 0o777)
        override = ["--entrypoint", shlex.quote(bypass[0])] if bypass else []
        argv = [*base, "run", "--rm", "-T", "--name", container, "-v", f"{temp}:{marker.parent}",
                *override, service, *bypass[1:]]
        try:
            proc = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        except FileNotFoundError as exc:
            raise ValueError("-f needs Docker Compose; use --evidence for an offline check") from exc
        except subprocess.TimeoutExpired:
            _cleanup(container)
            return {"exit_code": None, "marker": False, "timed_out": True}
        written = (Path(temp) / marker.name).is_file()
    return {"exit_code": proc.returncode, "marker": written, "timed_out": False}


def collect(files: Sequence[Path], services: Sequence[str], marker: str, timeout: float) -> dict[str, Any]:
    target = _marker(marker)
    if not 0 < len(services) <= MAX_SERVICES or len(set(services)) != len(services):
        raise ValueError(f"expected 1 to {MAX_SERVICES} distinct --service names")
    base = _compose_base(files)
    config = _render_compose(base)
    missing = [service for service in services if not _name(service) or service not in config["services"]]
    if missing:
        raise ValueError(f"not services in the rendered Compose config: {', '.join(map(repr, missing))}")
    rows = []
    for service in services:
        entry = _probe(base, service, target, (), timeout)
        source, command = _resolve(config, service)
        row: dict[str, Any] = {
            "service": service, "entrypoint_source": source,
            "command_argc": None if command is None else len(command),
            "entrypoint_run": entry, "bypass_run": None,
        }
        if classify(row)[1] == "bypass_run_missing":
            assert command
            row["bypass_run"] = _probe(base, service, target, command, timeout)
        rows.append(row)
    return {"schema": SCHEMA, "marker": str(target), "services": rows}


def _run_text(run: dict[str, Any] | None) -> str:
    if run is None:
        return "not run"
    if run["timed_out"]:
        return "timed out"
    return f"exit {run['exit_code']}, marker {'yes' if run['marker'] else 'no'}"


def format_text(report: dict[str, Any]) -> str:
    rows = report["services"]
    lines = [f"Compose entrypoint dispatch for {report['marker']}: {len(rows)} services; "
             f"swallowed: {report['swallowed']}; all dispatched: {report['ok']}"]
    for row in rows:
        lines.append(
            f"{row['service']}: {row['status']} — {row['reason'].replace('_', ' ')} "
            f"(entrypoint {row['entrypoint_source']}: {_run_text(row['entrypoint_run'])}; "
            f"bypassed: {_run_text(row['bypass_run'])})"
        )
    if report["swallowed"]:
        lines.append('A swallowing entrypoint exits without running its arguments; end it with exec "$@".')
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.compose is not None and (not args.service or args.marker is None):
        parser.error("-f needs --service and --marker")
    if args.evidence is not None and (args.service or args.marker is not None):
        parser.error("--evidence already names the services and the marker")
    try:
        evidence = (_read_json(args.evidence) if args.evidence is not None
                    else collect(args.compose, args.service, args.marker, args.timeout))
        report = analyze(evidence)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(args: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_run(code: int | None, marker: bool = False) -> dict[str, Any]:
    return {"exit_code": code, "marker": marker, "timed_out": code is None}


def _dst_cases() -> list[tuple[str, str, int | None, dict[str, Any], dict[str, Any] | None, str]]:
    return [
        ("swallow", "image", 2, _dst_run(0), _dst_run(0, True), "swallowed"),
        ("swallow_fail", "compose", 3, _dst_run(0), _dst_run(1, True), "swallowed"),
        ("exec", "image", 2, _dst_run(0, True), None, "dispatched"),
        ("exec_fail", "compose", 1, _dst_run(1, True), None, "dispatched"),
        ("crash", "image", 2, _dst_run(127), None, "entrypoint_failed"),
        ("plain", "none", 2, _dst_run(0), None, "no_marker"),
        ("silent", "image", 2, _dst_run(0), _dst_run(0), "no_marker"),
        ("empty", "compose", 0, _dst_run(0), None, "no_command"),
        ("hung", "image", 2, _dst_run(None), None, "unmeasured"),
        ("hung_bypass", "image", 2, _dst_run(0), _dst_run(None), "unmeasured"),
        ("missing", "image", 2, _dst_run(0), None, "unmeasured"),
        ("unknown", "unknown", None, _dst_run(0), None, "unmeasured"),
    ]


def _dst_evidence(cases: Sequence[tuple[Any, ...]]) -> dict[str, Any]:
    services = [
        {"service": name, "entrypoint_source": source, "command_argc": argc,
         "entrypoint_run": entry, "bypass_run": bypass}
        for name, source, argc, entry, bypass, _status in cases
    ]
    return {"schema": SCHEMA, "marker": "/logs/verifier/reward.txt", "services": services}


def _dst_simulate() -> None:
    rng = random.Random(20261207)
    cases = _dst_cases()
    expected = {case[0]: case[5] for case in cases}
    for _ in range(64):
        picked = rng.sample(cases, rng.randint(1, len(cases)))
        report = analyze(_dst_evidence(picked))
        names = [row["service"] for row in report["services"]]
        assert names == sorted(case[0] for case in picked)
        assert all(row["status"] == expected[row["service"]] for row in report["services"])
        swallowed = sum(expected[name] == "swallowed" for name in names)
        assert report["swallowed"] == swallowed
        assert report["ok"] == all(expected[name] == "dispatched" for name in names)
    faults: list[tuple[str, Any]] = [
        ("schema", 2), ("marker", "relative/reward.txt"), ("marker", "/reward.txt"),
        ("services", []), ("services", [_dst_evidence(cases[:1])["services"][0]] * 2),
    ]
    for key, value in faults:
        broken = _dst_evidence(cases)
        broken[key] = value
        _dst_expect_invalid(broken)
    for field, value in (("command_argc", True), ("entrypoint_source", "shell"), ("command_argc", None),
                         ("entrypoint_run", {"exit_code": 0, "marker": 1, "timed_out": False}),
                         ("entrypoint_run", {"exit_code": None, "marker": True, "timed_out": True}),
                         ("bypass_run", {"exit_code": 999, "marker": False, "timed_out": False})):
        broken = _dst_evidence(cases[:1])
        broken["services"][0][field] = value
        _dst_expect_invalid(broken)


def _dst_expect_invalid(evidence: dict[str, Any]) -> None:
    try:
        analyze(evidence)
    except ValueError:
        return
    raise AssertionError(f"accepted malformed evidence {canon(evidence)}")


def _dst_cli(root: Path) -> None:
    evidence, out = root / "evidence.json", root / "report.json"
    evidence.write_text(canon(_dst_evidence(_dst_cases()[2:4])), encoding="utf-8")
    code, text, errors = _dst_capture(("--evidence", str(evidence), "--json", "--strict"))
    assert code == 0 and not errors and json.loads(text)["ok"] is True and text == canon(json.loads(text)) + "\n"
    evidence.write_text(canon(_dst_evidence(_dst_cases()[:4])), encoding="utf-8")
    code, text, errors = _dst_capture(("--evidence", str(evidence), "--json", "--strict"))
    data = json.loads(text)
    assert code == 1 and not errors and data["swallowed"] == 2 and data["ok"] is False
    assert _dst_capture(("--evidence", str(evidence), "--json")) == (0, text, "")
    assert _dst_capture(("--evidence", str(evidence), "--json", "--out", str(out))) == (0, "", "")
    assert out.read_text(encoding="utf-8") == text
    code, summary, errors = _dst_capture(("--evidence", str(evidence)))
    assert code == 0 and not errors and "swallow: swallowed" in summary and 'exec "$@"' in summary
    for argv in (("--evidence", str(evidence), "--marker", "/a/b"), ("-f", str(evidence)),
                 ("--evidence", str(evidence), "--timeout", "0"), ()):
        code, text, errors = _dst_capture(argv)
        assert code == 2 and not text and errors
    evidence.write_text('{"schema": 1, "schema": 1}', encoding="utf-8")
    code, text, errors = _dst_capture(("--evidence", str(evidence)))
    assert code == 2 and not text and "duplicate" in errors
    code, text, errors = _dst_capture(("--help",))
    assert code == 0 and not errors and all(flag in text for flag in ("--evidence", "--marker", "--strict", "--out"))


def _dst_config() -> dict[str, Any]:
    secret = "--dst-secret-must-not-be-reported"
    return {"name": "proj", "services": {
        "gate": {"image": "suite:gate", "command": ["bash", "/tests/test.sh"]},
        "exec": {"image": "suite:exec", "entrypoint": ["/entry.sh"], "command": ["bash", "/tests/test.sh"]},
        "slow": {"image": "suite:gate"},
        "plain": {"image": "suite:plain"},
        "built": {"build": {"context": "."}},
        "quoted": {"image": "suite:gate", "entrypoint": "/entry.sh", "command": ["/opt/my tool/run", secret]},
    }}


def _dst_docker(calls: list[list[str]], faults: set[str]) -> Any:
    images = {"suite:gate": {"Entrypoint": ["/entry.sh"], "Cmd": ["true"]},
              "suite:plain": {"Entrypoint": None, "Cmd": ["python", "v.py"]}}
    outcomes = {("gate", False): 0, ("gate", True): 1, ("exec", False): 0, ("plain", False): 0,
                ("built", False): 0, ("quoted", False): 0, ("quoted", True): 0}
    writes = {("gate", True), ("exec", False), ("quoted", True)}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["check"] is False and kwargs["timeout"] > 0
        calls.append(list(argv))
        if "config" in argv:
            if "config_fail" in faults:
                return subprocess.CompletedProcess(argv, 17, "", "")
            Path(argv[-1]).write_text(canon(_dst_config()), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["docker", "image", "inspect"]:
            config = images.get(argv[3])
            stdout = "[]" if config is None else canon([{"Config": config}])
            return subprocess.CompletedProcess(argv, int(config is None), stdout, "")
        if argv[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(argv, int("rm_fail" in faults), "", "")
        bypassed = "--entrypoint" in argv
        service = argv[argv.index("--entrypoint") + 2] if bypassed else argv[argv.index("-v") + 2]
        if service == "slow":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        host, _, target = argv[argv.index("-v") + 1].partition(":")
        assert target == "/logs/verifier" and not any(Path(host).iterdir())
        if (service, bypassed) in writes:
            (Path(host) / "reward.txt").write_text("1\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, outcomes[service, bypassed], "", "")

    return run


def _dst_live(root: Path) -> None:
    compose = root / "compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    argv = ["-f", str(compose), "--marker", "/logs/verifier/reward.txt", "--json", "--strict", "--timeout", "5"]
    for name in ("gate", "exec", "slow", "plain", "built", "quoted"):
        argv.extend(("--service", name))
    calls: list[list[str]] = []
    with patch.object(subprocess, "run", side_effect=_dst_docker(calls, set())):
        code, text, errors = _dst_capture(argv)
    report = json.loads(text)
    assert code == 1 and not errors and "dst-secret" not in text and report["swallowed"] == 2
    statuses = {row["service"]: (row["status"], row["entrypoint_source"]) for row in report["services"]}
    assert statuses == {
        "gate": ("swallowed", "image"), "exec": ("dispatched", "compose"), "slow": ("unmeasured", "image"),
        "plain": ("no_marker", "none"), "built": ("unmeasured", "unknown"), "quoted": ("swallowed", "compose"),
    }
    runs = [call for call in calls if "run" in call[:6]]
    assert len(runs) == 8 and sum("--entrypoint" in call for call in runs) == 2
    quoted = next(call for call in runs if "--entrypoint" in call and call[-1].startswith("--dst"))
    assert shlex.split(quoted[quoted.index("--entrypoint") + 1]) == ["/opt/my tool/run"]
    assert ["docker", "image", "inspect", "proj-built"] in calls
    assert sum(call[:3] == ["docker", "rm", "-f"] for call in calls) == 1
    for faults in ({"config_fail"}, {"rm_fail"}):
        with patch.object(subprocess, "run", side_effect=_dst_docker([], faults)):
            code, text, errors = _dst_capture(argv)
        assert code == 2 and not text and errors
    with patch.object(subprocess, "run", side_effect=FileNotFoundError("docker")):
        code, text, errors = _dst_capture(argv)
    assert code == 2 and not text and "--evidence" in errors
    with patch.object(subprocess, "run", side_effect=_dst_docker([], set())):
        code, text, errors = _dst_capture([*argv, "--service", "absent"])
    assert code == 2 and not text and "absent" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        _dst_simulate()
        _dst_cli(Path(tmp).resolve())
        _dst_live(Path(tmp).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
