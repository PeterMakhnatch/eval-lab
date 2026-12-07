from __future__ import annotations

import argparse
import io
import json
import random
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, TypeGuard
from unittest.mock import patch

from .rt_common import canon

MAX_CONFIG_FILES = 32
MAX_JSON_BYTES = 16 << 20
COMPOSE_TIMEOUT_SECONDS = 30
_MAX_SERVICES = 4096
_MAX_DEPENDENCIES = 65536
_MAX_IMAGES = 16384
_MAX_REFS = 1024
_MAX_NAME = 4096
_MAX_TEST_LENGTH = 131072


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_health_dependency",
        description="Check whether each service_healthy dependency has a configured healthcheck. "
        "This checks configuration, not container health; it does not start containers or run probes.",
        epilog="Example: docker image inspect db:1 > images.json; then run this module with "
        "-f compose.yaml -f compose.override.yaml --image-inspect images.json --strict.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "-f", "--file", "--compose", type=Path, action="append", dest="compose", metavar="FILE",
        help="local Compose file; repeat in merge order (base first). Uses docker compose config.",
    )
    source.add_argument(
        "--config", type=Path, metavar="JSON",
        help="read already merged docker compose config --format json output without Docker",
    )
    parser.add_argument(
        "--image-inspect", type=Path, metavar="JSON",
        help="docker image inspect output for the deployment images; an uninspected default is unknown",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument(
        "--strict", action="store_true",
        help="exit 1 for any missing, unknown or undefined target check, including optional dependencies",
    )
    parser.add_argument("--out", type=Path, help="write the report to this path instead of stdout")
    return parser


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return result


def _read_json(path: Path) -> object:
    if not path.is_file():
        raise ValueError(f"{path}: expected a regular JSON file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError(f"{path}: input exceeds {MAX_JSON_BYTES} bytes")
    try:
        return json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path}: invalid or excessively nested JSON ({exc})") from exc


def _render_compose(files: Sequence[Path]) -> object:
    if not 1 <= len(files) <= MAX_CONFIG_FILES:
        raise ValueError(f"expected 1 to {MAX_CONFIG_FILES} Compose files in merge order")
    command = ["docker", "compose"]
    for path in files:
        if not path.is_file():
            raise ValueError(f"{path}: expected a regular Compose file")
        command.extend(("-f", str(path)))
    with tempfile.TemporaryDirectory(prefix="compose-health-") as temp:
        config = Path(temp) / "config.json"
        command.extend(("config", "--format", "json", "--output", str(config)))
        try:
            proc = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=COMPOSE_TIMEOUT_SECONDS, check=False,
            )
        except FileNotFoundError as exc:
            raise ValueError("-f needs Docker Compose; use --config for an offline check") from exc
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"docker compose config timed out after {COMPOSE_TIMEOUT_SECONDS} seconds") from exc
        if proc.returncode != 0:
            raise ValueError(f"docker compose config exited {proc.returncode}; run it with the same -f files for details")
        return _read_json(config)


def _name(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= _MAX_NAME and not any(
        char.isspace() or not char.isprintable() for char in value
    )


def _object(value: object, field: str, limit: int) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > limit:
        raise ValueError(f"invalid {field} object")
    return value


def _test_state(test: object, compose: bool) -> str:
    if test is None or test == []:
        return "inherit"
    if compose and isinstance(test, str):
        if 0 < len(test) <= _MAX_TEST_LENGTH:
            return "configured"
        return "malformed"
    if not isinstance(test, list) or len(test) > _MAX_REFS:
        return "malformed"
    if not all(isinstance(part, str) and len(part) <= _MAX_TEST_LENGTH for part in test):
        return "malformed"
    if sum(map(len, test)) > _MAX_TEST_LENGTH:
        return "malformed"
    if test == ["NONE"]:
        return "disabled"
    if len(test) >= 2 and test[0] in ("CMD", "CMD-SHELL"):
        return "configured"
    return "malformed"


def _compose_healthcheck(service: dict[str, Any]) -> str:
    healthcheck = service.get("healthcheck")
    if healthcheck is None:
        return "inherit"
    healthcheck = _object(healthcheck, "healthcheck", _MAX_REFS)
    disable = healthcheck.get("disable", False)
    if not isinstance(disable, bool):
        raise ValueError("invalid healthcheck.disable")
    state = _test_state(healthcheck.get("test"), True)
    if state == "malformed":
        raise ValueError("invalid healthcheck.test")
    return "disabled" if disable else state


def _image_healthcheck(record: dict[str, Any]) -> tuple[str, str]:
    config = record.get("Config")
    if not isinstance(config, dict) or len(config) > _MAX_REFS:
        return "unknown", "image_healthcheck_malformed"
    healthcheck = config.get("Healthcheck")
    if healthcheck is None:
        return "missing", "image_healthcheck_absent"
    if not isinstance(healthcheck, dict) or len(healthcheck) > _MAX_REFS:
        return "unknown", "image_healthcheck_malformed"
    state = _test_state(healthcheck.get("Test"), False)
    if state == "configured":
        return "configured", "image_healthcheck_configured"
    if state == "disabled":
        return "missing", "image_healthcheck_disabled"
    if state == "inherit":
        return "missing", "image_healthcheck_absent"
    return "unknown", "image_healthcheck_malformed"


def _image_key(ref: str) -> str:
    if ref.startswith("sha256:") and "/" not in ref and "@" not in ref:
        return ref
    name, at, digest = ref.partition("@")
    tag_start = name.rfind(":")
    if tag_start > name.rfind("/"):
        name, tag = name[:tag_start], name[tag_start + 1:]
    else:
        tag = "latest"
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost" or first.lower() != first):
        registry, repository = first, rest
    else:
        registry, repository = "docker.io", name
    if registry == "index.docker.io":
        registry = "docker.io"
    if registry == "docker.io" and "/" not in repository:
        repository = f"library/{repository}"
    suffix = f"@{digest}" if at else f":{tag}"
    return f"{registry}/{repository}{suffix}"


def _image_refs(record: dict[str, Any]) -> tuple[set[str], str | None, bool]:
    refs: set[str] = set()
    identity = record.get("Id")
    malformed = "Id" in record and not _name(identity)
    if _name(identity):
        refs.add(_image_key(identity))
    else:
        identity = None
    for field in ("RepoTags", "RepoDigests"):
        values = record.get(field)
        if values is None:
            continue
        if not isinstance(values, list) or len(values) > _MAX_REFS:
            malformed = True
            continue
        for ref in values:
            if not _name(ref):
                malformed = True
                continue
            refs.add(_image_key(ref))
    return refs, identity, malformed or not refs


def _image_index(images: object) -> dict[str, tuple[str | None, str, str]]:
    if not isinstance(images, list) or len(images) > _MAX_IMAGES:
        raise ValueError("invalid image inspect list")
    index: dict[str, tuple[str | None, str, str]] = {}
    ref_count = 0
    for record in images:
        if not isinstance(record, dict) or len(record) > _MAX_REFS:
            continue
        refs, identity, invalid = _image_refs(record)
        status, reason = ("unknown", "image_identity_malformed") if invalid else _image_healthcheck(record)
        entry = (identity, status, reason)
        ref_count += len(refs)
        if ref_count > _MAX_DEPENDENCIES:
            raise ValueError("too many image identities")
        for ref in refs:
            previous = index.get(ref)
            if previous is None:
                index[ref] = entry
            elif identity is None or previous != entry:
                index[ref] = (None, "unknown", "image_identity_ambiguous")
    return index


def _resolve_target(
    service: dict[str, Any] | None,
    index: dict[str, tuple[str | None, str, str]],
) -> tuple[str | None, str, str]:
    if service is None:
        return None, "undefined", "target_service_undefined"
    image = service.get("image")
    if image is not None and not _name(image):
        raise ValueError("invalid service.image")
    state = _compose_healthcheck(service)
    if state == "disabled":
        return image, "missing", "compose_healthcheck_disabled"
    if state == "configured":
        return image, "configured", "compose_healthcheck_configured"
    if image is None:
        return None, "unknown", "target_image_unspecified"
    inspected = index.get(_image_key(image))
    if inspected is None:
        return image, "unknown", "image_not_inspected"
    if inspected[0] is not None and index[_image_key(inspected[0])][0] is None:
        return image, "unknown", "image_identity_ambiguous"
    return image, inspected[1], inspected[2]


def _healthy_dependencies(service: dict[str, Any]) -> tuple[int, list[tuple[str, bool]]]:
    dependencies = service.get("depends_on")
    if dependencies is None:
        return 0, []
    if isinstance(dependencies, list):
        if len(dependencies) > _MAX_SERVICES or not all(map(_name, dependencies)):
            raise ValueError("invalid short depends_on")
        return len(dependencies), []
    dependencies = _object(dependencies, "depends_on", _MAX_SERVICES)
    edges = []
    for target, spec in dependencies.items():
        if not _name(target):
            raise ValueError("invalid dependency target")
        spec = _object(spec, "dependency", _MAX_REFS)
        condition = spec.get("condition", "service_started")
        if condition not in ("service_started", "service_healthy", "service_completed_successfully"):
            raise ValueError("invalid dependency condition")
        required = spec.get("required", True)
        if not isinstance(required, bool):
            raise ValueError("invalid dependency required")
        if condition == "service_healthy":
            edges.append((target, required))
    return len(dependencies), edges


def analyze(config: object, images: object) -> dict[str, Any]:
    config = _object(config, "Compose config", _MAX_REFS)
    services = _object(config.get("services"), "services", _MAX_SERVICES)
    for name, service in services.items():
        if not _name(name):
            raise ValueError("invalid service name")
        _object(service, "service", _MAX_REFS)
    index = _image_index(images)
    resolved: dict[str, tuple[str | None, str, str]] = {}
    edges = []
    dependency_count = 0
    for name, service in services.items():
        count, dependencies = _healthy_dependencies(service)
        dependency_count += count
        if dependency_count > _MAX_DEPENDENCIES:
            raise ValueError("too many service dependencies")
        for target, required in dependencies:
            if target not in resolved:
                resolved[target] = _resolve_target(services.get(target), index)
            image, status, reason = resolved[target]
            edges.append({
                "service": name, "target": target, "required": required,
                "image": image, "status": status, "reason": reason,
            })
    edges.sort(key=lambda edge: (edge["service"], edge["target"]))
    return {"schema": 1, "ok": all(edge["status"] == "configured" for edge in edges), "edges": edges}


def _format_text(report: dict[str, Any]) -> str:
    edges = report["edges"]
    lines = [f"service_healthy dependencies: {len(edges)}; all checks configured: {report['ok']}"]
    for row in edges:
        requirement = "required" if row["required"] else "optional"
        image = row["image"] or "(unspecified)"
        reason = row["reason"].replace("_", " ")
        lines.append(
            f"{row['service']} -> {row['target']} ({requirement}, image={image}): {row['status']} — {reason}"
        )
    if any(row["reason"] == "image_not_inspected" for row in edges):
        lines.append("Supply --image-inspect for the deployed image to resolve its healthcheck default.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = _read_json(args.config) if args.config is not None else _render_compose(args.compose)
        images = [] if args.image_inspect is None else _read_json(args.image_inspect)
        report = analyze(config, images)
        text = canon(report) if args.json else _format_text(report)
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


def _dst_simulate() -> None:
    rng = random.Random(11427)
    secret = "dst-command-must-not-be-reported"
    probe = {"test": ["CMD-SHELL", secret]}
    timing = {"interval": "10s", "retries": 3}
    healthy = {"RepoTags": ["test:healthy"], "Config": {"Healthcheck": {"Test": ["CMD", secret]}}}
    unchecked = {"RepoTags": ["test:empty"], "Config": {}}
    disabled = {"RepoTags": ["test:none"], "Config": {"Healthcheck": {"Test": ["NONE"]}}}
    cases = [
        ("override", "test:empty", probe, "configured", "configured"),
        ("explicit", "test:unknown", {"test": ["CMD", secret]}, "configured", "configured"),
        ("inherited", "test:healthy", {}, "configured", "unknown"),
        ("empty", "test:empty", {}, "missing", "unknown"),
        ("none", "test:none", {}, "missing", "unknown"),
        ("unknown", "test:unknown", {}, "unknown", "unknown"),
        ("timed_healthy", "test:healthy", timing, "configured", "unknown"),
        ("timed_empty", "test:empty", timing, "missing", "unknown"),
        ("timed_unknown", "test:unknown", timing, "unknown", "unknown"),
        ("disabled", "test:healthy", {"disable": True}, "missing", "missing"),
        ("none_override", "test:healthy", {"test": ["NONE"]}, "missing", "missing"),
    ]
    for iteration in range(24):
        rng.shuffle(cases)
        images = [healthy, unchecked, disabled] if iteration % 2 == 0 else []
        rng.shuffle(images)
        services: dict[str, Any] = {
            "a": {"depends_on": {}}, "z": {"depends_on": {}},
            "short": {"depends_on": ["inherited"]},
            "ignored": {"depends_on": {"inherited": {"condition": "service_started"},
                                       "empty": {"condition": "service_completed_successfully"}}},
        }
        expected = {}
        for target, image, healthcheck, status, unavailable in cases:
            services[target] = {"image": image}
            if healthcheck:
                services[target]["healthcheck"] = healthcheck
            source = rng.choice(("a", "z"))
            dependency: dict[str, Any] = {"condition": "service_healthy"}
            required = rng.choice((True, False))
            if not required or rng.choice((True, False)):
                dependency["required"] = required
            services[source]["depends_on"][target] = dependency
            expected[source, target] = (required, image, status if images else unavailable)
        services["a"]["depends_on"]["absent"] = {"condition": "service_healthy", "required": False}
        order = list(services)
        rng.shuffle(order)
        report = analyze({"services": {name: services[name] for name in order}}, images)
        assert report["schema"] == 1 and report["ok"] is False
        assert secret not in canon(report)
        expected_keys = sorted([*expected, ("a", "absent")])
        assert [(e["service"], e["target"]) for e in report["edges"]] == expected_keys
        for edge in report["edges"]:
            assert isinstance(edge["reason"], str) and edge["reason"]
            if edge["target"] == "absent":
                assert edge["required"] is False and edge["status"] == "undefined"
            else:
                key = (edge["service"], edge["target"])
                assert (edge["required"], edge["image"], edge["status"]) == expected[key]


def _dst_config(target: dict[str, Any], required: bool = True) -> dict[str, Any]:
    dependency = {"condition": "service_healthy", "required": required}
    app = {"image": "example:app", "depends_on": {"db": dependency}}
    return {"services": {"app": app, "db": target}}


def _dst_images() -> None:
    digest = "sha256:" + "a" * 64
    tag = "registry:5000/db"
    image = {"RepoTags": ["db:latest", "docker.io/quay.io/db:1"],
             "RepoDigests": [f"{tag}@{digest}"], "Config": {"Healthcheck": {"Test": ["CMD", "probe"]}}}
    for ref, status in (
        ("docker.io/library/db", "configured"), (f"{tag}:stable@{digest}", "configured"),
        ("quay.io/db:1", "unknown"), (f"another:5000/db@{digest}", "unknown"),
    ):
        config = _dst_config({"image": ref, "healthcheck": {"test": []}})
        assert analyze(config, [image])["edges"][0]["status"] == status
    config = _dst_config({"image": "db"})
    conflict = {"RepoTags": ["db:latest"], "Config": {}}
    for records in ([image, conflict], [conflict, image]):
        assert analyze(config, records)["edges"][0]["status"] == "unknown"
    config = _dst_config({"image": "db", "healthcheck": {"test": "NONE"}})
    assert analyze(config, [conflict])["ok"]


def _dst_cli(root: Path) -> None:
    config, images, out = (root / name for name in ("compose.json", "images.json", "report.json"))
    config.write_text(canon(_dst_config({"image": "example:db"})), encoding="utf-8")
    images.write_text(canon([{"RepoTags": ["example:db"], "Config": {"Healthcheck": {"Test": ["CMD", "probe"]}}}]),
                      encoding="utf-8")
    args = ("--config", str(config), "--json")
    code, text, errors = _dst_capture((*args, "--image-inspect", str(images), "--strict"))
    data = json.loads(text)
    assert code == 0 and not errors and data["ok"] is True
    assert data["edges"][0]["status"] == "configured" and text == canon(data) + "\n"
    config.write_text(canon(_dst_config({"image": "example:db"}, required=False)), encoding="utf-8")
    code, text, errors = _dst_capture((*args, "--strict"))
    data = json.loads(text)
    assert code == 1 and not errors and data["ok"] is False
    assert data["edges"][0]["status"] == "unknown" and data["edges"][0]["required"] is False
    assert _dst_capture(args) == (0, text, "")
    assert _dst_capture((*args, "--out", str(out))) == (0, "", "")
    assert out.read_text(encoding="utf-8") == text == canon(data) + "\n"
    code, summary, errors = _dst_capture(("--config", str(config)))
    assert code == 0 and not errors and "app -> db" in summary and "unknown" in summary
    images.write_text("{", encoding="utf-8")
    code, text, errors = _dst_capture((*args, "--image-inspect", str(images)))
    assert code == 2 and not text and errors
    config.write_text("{", encoding="utf-8")
    code, text, errors = _dst_capture(args)
    assert code == 2 and not text and errors
    code, text, errors = _dst_capture(("--help",))
    assert code == 0 and not errors and all(flag in text for flag in ("--config", "--compose", "--strict", "--out"))


def _dst_layers(root: Path) -> None:
    base, override = root / "base.yaml", root / "override.yaml"
    base.write_text("services:\n  db:\n    image: example:db\n    healthcheck:\n      disable: true\n"
                    "  app:\n    image: example:app\n    depends_on:\n      db:\n        condition: service_healthy\n", encoding="utf-8")
    override.write_text("services:\n  db:\n    healthcheck:\n      disable: false\n      test: [CMD, probe]\n", encoding="utf-8")
    observed = []

    def compose(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert list(argv[-5:-1]) == ["config", "--format", "json", "--output"]
        layers = tuple(argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg in ("-f", "--file"))
        observed.append(layers)
        if layers == (str(base), str(override)):
            healthcheck: dict[str, Any] = {"disable": False, "test": ["CMD", "probe"]}
        elif layers == (str(override), str(base)):
            healthcheck = {"disable": True, "test": ["CMD", "probe"]}
        else:
            return subprocess.CompletedProcess(argv, 17, "", "simulated compose failure")
        Path(argv[-1]).write_text(canon(_dst_config({"image": "example:db", "healthcheck": healthcheck})),
                                  encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    with patch.object(subprocess, "run", side_effect=compose):
        for first, second, status in ((base, override, "configured"), (override, base, "missing")):
            code, text, errors = _dst_capture(("-f", str(first), "--compose", str(second), "--strict", "--json"))
            assert code == int(status != "configured") and not errors
            assert json.loads(text)["edges"][0]["status"] == status
        code, text, errors = _dst_capture(("-f", str(base), "--json"))
        assert code == 2 and not text and errors
    assert observed == [(str(base), str(override)), (str(override), str(base)), (str(base),)]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        _dst_simulate()
        _dst_images()
        _dst_cli(Path(tmp).resolve())
        _dst_layers(Path(tmp).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
