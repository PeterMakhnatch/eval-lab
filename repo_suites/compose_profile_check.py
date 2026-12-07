from __future__ import annotations

import argparse
import json
import random
import sys
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from . import builder, spec
from .rt_common import canon

SCHEMA = 1
MAX_LINES = 8_000
MAX_LINE_CHARS = 16_384
MAX_FILE_BYTES = 1 << 20
MAX_SERVICES = 256
MAX_SEATS = 64
MAX_PROFILES = 32
MAX_EXTENDS = 8
MAX_SUITES = 128
MAX_COMPOSE_FILES = 8
DST_SEED = 20261207
DST_ROUNDS = 24
COMPOSE_NAMES = ("docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml")
NAME_RE = spec.SEAT_RE
NULL_VALUES = frozenset(("", "null", "~", "Null", "NULL"))


@dataclass(frozen=True)
class Service:
    profiles: tuple[str, ...] | None
    extends: str | None


@dataclass(frozen=True)
class Suite:
    name: str
    label: str
    seats: tuple[str, ...]
    services: Mapping[str, Service]


def _name_arg(raw: str) -> str:
    if NAME_RE.fullmatch(raw) is None:
        raise argparse.ArgumentTypeError(f"invalid name: {raw!r}")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_profile_check",
        description="Report required seats disabled by Compose profiles or missing a service, without starting containers.",
    )
    parser.add_argument("task_dirs", nargs="*", type=Path, metavar="TASK_DIR")
    parser.add_argument("--task", help="check only this built-in task")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), help="built-in mode filter")
    parser.add_argument("--compose", action="append", type=Path, help="compose file; later files override earlier services")
    parser.add_argument("--compose-profile", action="append", type=_name_arg, help="active Compose profile; repeat to enable more")
    parser.add_argument("--service", action="append", type=_name_arg, help="service named on the command line; enables it and its profiles")
    parser.add_argument("--seat", action="append", type=_name_arg, help="required seat; replaces seats discovered from the task")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a required seat is disabled or missing")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _body(raw: str, lineno: int) -> str:
    if len(raw) > MAX_LINE_CHARS or "\t" in raw:
        raise ValueError(f"line {lineno}: tab or overlong line is not allowed")
    quoted = '"' in raw or "'" in raw
    if not quoted and any(char in raw for char in "*&!"):
        raise ValueError(f"line {lineno}: compose aliases and tags are not supported")
    return (raw if quoted else raw.split(" #", 1)[0]).strip()


def _scalar(raw: str, lineno: int, kind: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] == '"':
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {lineno}: invalid quoted {kind}") from exc
        if not isinstance(parsed, str):
            raise ValueError(f"line {lineno}: {kind} must be a string")
        value = parsed
    elif len(value) >= 2 and value[0] == value[-1] and value[0] == "'":
        value = value[1:-1].replace("''", "'")
    if NAME_RE.fullmatch(value) is None:
        raise ValueError(f"line {lineno}: invalid {kind}: {value!r}")
    return value


def _names(raw: str, lineno: int) -> tuple[str, ...]:
    if len(raw) < 2 or raw[0] != "[" or raw[-1] != "]":
        raise ValueError(f"line {lineno}: profiles must be a list")
    parts = [part.strip() for part in raw[1:-1].split(",") if part.strip()]
    if len(parts) > MAX_PROFILES:
        raise ValueError(f"line {lineno}: more than {MAX_PROFILES} profiles")
    return tuple(dict.fromkeys(_scalar(part, lineno, "profile") for part in parts))


def _store(services: dict[str, Service], name: str | None, profiles: list[str] | None, extends: str | None) -> None:
    if name is None:
        return
    if len(services) >= MAX_SERVICES or (profiles is not None and len(profiles) > MAX_PROFILES):
        raise ValueError(f"service {name} exceeds the service or profile bound")
    packed = None if profiles is None else tuple(dict.fromkeys(profiles))
    services[name] = Service(packed, extends)


def _yaml_services(text: str) -> dict[str, Service]:
    services: dict[str, Service] = {}
    in_services = saw = False
    current: str | None = None
    profiles: list[str] | None = None
    extends: str | None = None
    collecting = extend_block = False
    seen: set[str] = set()
    lines = text.splitlines()
    if len(lines) > MAX_LINES:
        raise ValueError(f"compose file has more than {MAX_LINES} lines")
    for lineno, raw in enumerate(lines, 1):
        body = _body(raw, lineno)
        if not body or (body in ("---", "...") and not saw):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            _store(services, current, profiles, extends)
            current, in_services = None, False
            if body == "services:":
                if saw:
                    raise ValueError(f"line {lineno}: duplicate services mapping")
                in_services = saw = True
            elif body.startswith(("include:", "services:")):
                raise ValueError(f"line {lineno}: unsupported top-level {body.split(':', 1)[0]}")
            continue
        if not in_services:
            continue
        if indent == 2:
            _store(services, current, profiles, extends)
            name = body[:-1]
            if not body.endswith(":") or NAME_RE.fullmatch(name) is None or name in services:
                raise ValueError(f"line {lineno}: invalid or duplicate service header: {body!r}")
            current, profiles, extends, collecting, extend_block, seen = name, None, None, False, False, set()
            continue
        if current is None:
            raise ValueError(f"line {lineno}: expected a service name")
        if collecting and indent > 4:
            if not body.startswith("- "):
                raise ValueError(f"line {lineno}: profiles must be a list of names")
            profiles = [*(profiles or ()), _scalar(body[2:], lineno, "profile")]
            continue
        if extend_block and body.startswith("file:"):
            raise ValueError(f"line {lineno}: cross-file extends is not resolved; pass files with --compose")
        if extend_block and body.startswith("service:"):
            extends = _scalar(body.split(":", 1)[1], lineno, "extends service")
            continue
        if indent != 4 or ":" not in body or body.split(":", 1)[0] in seen:
            if indent == 4 and ":" in body and body.split(":", 1)[0] in seen:
                raise ValueError(f"line {lineno}: duplicate service key {body.split(':', 1)[0]}")
            continue
        key, _, value = body.partition(":")
        seen.add(key)
        collecting = extend_block = False
        value = value.strip()
        if key == "profiles" and value in NULL_VALUES:
            collecting, profiles = True, None
        elif key == "profiles":
            profiles = list(_names(value, lineno))
        elif key == "extends" and value in NULL_VALUES:
            extend_block = True
        elif key == "extends":
            extends = _scalar(value, lineno, "extends service")
    if not saw:
        raise ValueError("compose file has no services mapping")
    _store(services, current, profiles, extends)
    return services


def _service_json(name: str, body: Mapping[str, Any]) -> Service:
    profiles, extends = body.get("profiles"), body.get("extends")
    if profiles is not None and (
        not isinstance(profiles, list) or len(profiles) > MAX_PROFILES or any(not isinstance(item, str) for item in profiles)
    ):
        raise ValueError(f"service {name}: profiles must be a list of names")
    if isinstance(extends, dict):
        if "file" in extends or not isinstance(extends.get("service"), str):
            raise ValueError(f"service {name}: extends needs a service in this compose model")
        extends = extends["service"]
    elif extends is not None and not isinstance(extends, str):
        raise ValueError(f"service {name}: extends needs a service in this compose model")
    packed = None if profiles is None else tuple(dict.fromkeys(_scalar(item, 1, "profile") for item in profiles))
    parent = None if extends is None else _scalar(extends, 1, "extends service")
    return Service(packed, parent)


def parse_compose(text: str) -> dict[str, Service]:
    stripped = text.lstrip()
    if not stripped:
        raise ValueError("compose file is empty")
    if stripped[0] == "[":
        raise ValueError("compose input must be a mapping")
    if stripped[0] != "{":
        return _yaml_services(text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"compose JSON is invalid: {exc.msg}") from exc
    raw = data.get("services") if isinstance(data, dict) else None
    if not isinstance(raw, dict) or len(raw) > MAX_SERVICES or "include" in data:
        raise ValueError("compose JSON needs a services mapping and cannot use include")
    parsed = {}
    for name, body in raw.items():
        if not isinstance(name, str) or NAME_RE.fullmatch(name) is None or not isinstance(body, dict):
            raise ValueError(f"invalid service entry: {name!r}")
        parsed[name] = _service_json(name, body)
    return parsed


def _read_text(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path}: file must be a regular file")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{path}: {exc.strerror or type(exc).__name__}") from exc
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"{path}: file exceeds {MAX_FILE_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: file is not UTF-8") from exc


def load_compose(path: Path) -> dict[str, Service]:
    try:
        return parse_compose(_read_text(path))
    except ValueError as exc:
        message = str(exc)
        prefix = f"{path}: "
        raise ValueError(message if message.startswith(prefix) else prefix + message) from exc


def merge_services(parts: Sequence[Mapping[str, Service]]) -> dict[str, Service]:
    if len(parts) > MAX_COMPOSE_FILES:
        raise ValueError(f"too many compose files: {len(parts)} > {MAX_COMPOSE_FILES}")
    merged: dict[str, Service] = {}
    for part in parts:
        for name, service in part.items():
            previous = merged.get(name)
            profiles = service.profiles if service.profiles is not None or previous is None else previous.profiles
            extends = service.extends if service.extends is not None or previous is None else previous.extends
            merged[name] = Service(profiles, extends)
    if len(merged) > MAX_SERVICES:
        raise ValueError(f"too many services: {len(merged)} > {MAX_SERVICES}")
    return merged


def _effective(services: Mapping[str, Service], name: str) -> tuple[str, ...] | None:
    seen: list[str] = []
    current = name
    for _ in range(MAX_EXTENDS):
        if current in seen:
            raise ValueError(f"extends cycle: {current}")
        seen.append(current)
        service = services.get(current)
        if service is None:
            raise ValueError(f"{seen[-2] if len(seen) > 1 else name} extends unknown service {current}")
        if service.profiles is not None or service.extends is None:
            return service.profiles
        current = service.extends
    raise ValueError(f"extends chain is longer than {MAX_EXTENDS}: {name}")


def _on(profiles: tuple[str, ...] | None, enabled: set[str], targeted: bool) -> bool:
    return targeted or profiles is None or any(profile in enabled for profile in profiles)


def check_suite(suite: Suite, active: Sequence[str], targeted: Sequence[str]) -> dict[str, Any]:
    assert suite.seats and len(suite.seats) <= MAX_SEATS and len(set(suite.seats)) == len(suite.seats)
    effective = {name: _effective(suite.services, name) for name in suite.services}
    expanded = set(active)
    for name in targeted:
        if name not in suite.services:
            raise ValueError(f"{suite.name}: targeted service is not defined: {name}")
        expanded.update(effective[name] or ())
    enabled, disabled, missing = [], [], []
    for seat in suite.seats:
        profiles = effective.get(seat)
        if seat not in suite.services:
            missing.append(seat)
        elif profiles is None or seat in targeted or any(item in expanded for item in profiles):
            enabled.append(seat)
        else:
            disabled.append({"seat": seat, "service": seat, "profiles": list(profiles)})
    assert len(enabled) + len(disabled) + len(missing) == len(suite.seats)
    return {
        "name": suite.name, "compose": suite.label, "required": list(suite.seats), "enabled": enabled,
        "disabled_by_profile": disabled, "missing_service": missing, "ok": not disabled and not missing,
    }


def _rows(rows: Sequence[Mapping[str, Any]], active: Sequence[str], targeted: Sequence[str]) -> dict[str, Any]:
    disabled = sum(len(row["disabled_by_profile"]) for row in rows)
    missing = sum(len(row["missing_service"]) for row in rows)
    return {
        "schema": SCHEMA, "ok": disabled == 0 and missing == 0, "active_profiles": list(active),
        "targeted": list(targeted), "suites": list(rows), "suites_checked": len(rows),
        "disabled_seats": disabled, "missing_seats": missing,
    }


def _seats(discovered: Sequence[str], override: Sequence[str] | None) -> tuple[str, ...]:
    chosen = tuple(override) if override else tuple(discovered)
    if not 0 < len(chosen) <= MAX_SEATS or len(set(chosen)) != len(chosen):
        raise ValueError(f"required seats must be unique and between 1 and {MAX_SEATS}")
    if any(NAME_RE.fullmatch(seat) is None for seat in chosen):
        raise ValueError("invalid required seat name")
    return tuple(sorted(chosen))


def _dedupe(items: Sequence[str] | None, kind: str) -> tuple[str, ...]:
    values = tuple(dict.fromkeys(items or ()))
    if len(items or ()) > MAX_SEATS or any(NAME_RE.fullmatch(value) is None for value in values):
        raise ValueError(f"invalid or too many {kind} names")
    return values


def _task_seats(task_dir: Path) -> tuple[str, ...]:
    toml_path = task_dir / "task.toml"
    agents: tuple[str, ...] | None = None
    if toml_path.is_file() and not toml_path.is_symlink():
        try:
            doc = tomllib.loads(_read_text(toml_path))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{toml_path}: invalid TOML: {exc}") from exc
        table = doc.get("agents") if isinstance(doc, dict) else None
        if isinstance(table, dict) and table:
            if len(table) > MAX_SEATS or any(not isinstance(name, str) for name in table):
                raise ValueError(f"{toml_path}: invalid [agents] table")
            agents = tuple(sorted(table))
    hub_path = task_dir / "environment" / "hub" / "hub_config.json"
    hub: tuple[str, ...] | None = None
    if hub_path.exists():
        try:
            payload = json.loads(_read_text(hub_path))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{hub_path}: invalid JSON: {exc.msg}") from exc
        found = payload.get("seats") if isinstance(payload, dict) else None
        if not isinstance(found, list) or not found or any(not isinstance(seat, str) for seat in found):
            raise ValueError(f"{hub_path}: seats must be a non-empty list of strings")
        if len(found) > MAX_SEATS or len(set(found)) != len(found):
            raise ValueError(f"{hub_path}: seats must be unique and at most {MAX_SEATS}")
        hub = tuple(sorted(found))
    if agents and hub and agents != hub:
        raise ValueError(f"{task_dir}: task.toml agents and hub seats differ")
    if not agents and not hub:
        raise ValueError(f"{task_dir}: no required seats in task.toml [agents] or hub_config.json")
    return _seats(agents or hub or (), None)


def _find_compose(task_dir: Path) -> Path:
    for root in (task_dir / "environment", task_dir):
        for name in COMPOSE_NAMES:
            path = root / name
            if path.is_symlink():
                raise ValueError(f"{path}: compose file must not be a symlink")
            if path.is_file():
                return path
    raise ValueError(f"{task_dir}: no compose file")


def _suites(
    task_dirs: Sequence[Path], task: str | None, mode: str | None,
    compose: Sequence[Path], seats: Sequence[str] | None,
) -> list[Suite]:
    override = None if not compose else merge_services(tuple(load_compose(path) for path in compose))
    label = "+".join(path.name for path in compose)
    if task_dirs:
        if task is not None or mode is not None:
            raise ValueError("--task and --mode select built-in suites; do not combine them with TASK_DIR")
        found = []
        for task_dir in task_dirs:
            if task_dir.is_symlink() or not task_dir.is_dir():
                raise ValueError(f"{task_dir}: task directory must be a regular directory")
            if override is None:
                path = _find_compose(task_dir)
                services, used = load_compose(path), path.relative_to(task_dir).as_posix()
            else:
                services, used = override, label
            found.append(Suite(task_dir.name, used, _seats(_task_seats(task_dir), seats), dict(services)))
        return found
    if compose and task is None and mode is None:
        if seats is None:
            raise ValueError("pass --seat when --compose is used without a task")
        assert override is not None
        return [Suite("compose", label, _seats(seats, None), dict(override))]
    contents = builder.all_contents()
    selected = tuple(content for content in contents if task is None or content.name == task)
    if not selected:
        raise ValueError(f"unknown task: {task}")
    wanted = spec.MODES if mode in (None, "all") else (mode,)
    suites: list[Suite] = []
    for content in selected:
        for value in wanted:
            if value not in content.modes:
                continue
            if override is None:
                rendered = builder.render_task(content, value, builder.DEFAULT_TOKEN_SEED)
                services, used = parse_compose(rendered["environment/docker-compose.yaml"]), "environment/docker-compose.yaml"
            else:
                services, used = override, label
            suites.append(Suite(spec.task_dir_name(content, value), used, _seats(spec.seats_for(content, value), seats), dict(services)))
            if len(suites) > MAX_SUITES:
                raise ValueError(f"too many suites: {len(suites)} > {MAX_SUITES}")
    if not suites:
        raise ValueError("no suites match the task and mode filters")
    return suites


def build_report(
    task_dirs: Sequence[Path] = (), task: str | None = None, mode: str | None = None,
    compose: Sequence[Path] = (), compose_profiles: Sequence[str] = (),
    targeted: Sequence[str] = (), seats: Sequence[str] | None = None,
) -> dict[str, Any]:
    assert all(isinstance(path, Path) for path in (*task_dirs, *compose))
    if len(compose) > MAX_COMPOSE_FILES:
        raise ValueError(f"too many compose files: {len(compose)} > {MAX_COMPOSE_FILES}")
    active, targets = _dedupe(compose_profiles, "profile"), _dedupe(targeted, "service")
    chosen = _seats((), seats) if seats else None
    suites = _suites(task_dirs, task, mode, compose, chosen)
    if not 0 < len(suites) <= MAX_SUITES or len({suite.name for suite in suites}) != len(suites):
        raise ValueError(f"suite names must be unique and at most {MAX_SUITES}")
    rows = [check_suite(suite, active, targets) for suite in sorted(suites, key=lambda suite: suite.name)]
    return _rows(rows, active, targets)


def format_text(report: Mapping[str, Any]) -> str:
    profiles = ",".join(report["active_profiles"]) or "-"
    targets = ",".join(report["targeted"]) or "-"
    lines = [f"Compose profile check active_profiles={profiles} targeted={targets}"]
    for suite in report["suites"]:
        status = "PASS" if suite["ok"] else "FAIL"
        lines.append(
            f"{status} {suite['name']} compose={suite['compose']} required={len(suite['required'])} "
            f"enabled={len(suite['enabled'])} disabled={len(suite['disabled_by_profile'])} missing={len(suite['missing_service'])}"
        )
        for row in suite["disabled_by_profile"]:
            lines.append(f"  disabled {row['seat']} service={row['service']} profiles={','.join(row['profiles']) or '-'}")
        lines.extend(f"  missing {seat}" for seat in suite["missing_service"])
    lines.append(
        f"ok={str(report['ok']).lower()} suites_checked={report['suites_checked']} "
        f"disabled_seats={report['disabled_seats']} missing_seats={report['missing_seats']}"
    )
    return "\n".join(lines) + "\n"


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    text = canon(report) + "\n" if args.json else format_text(report)
    if args.out is None:
        sys.stdout.write(text)
        return
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.task_dirs, args.task, args.mode, tuple(args.compose or ()),
            tuple(args.compose_profile or ()), tuple(args.service or ()), tuple(args.seat) if args.seat else None,
        )
        _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _yaml_for(defined: Mapping[str, tuple[str, ...] | None]) -> str:
    lines = ["services:"]
    for name, profiles in defined.items():
        lines.extend((f"  {name}:", "    image: scratch"))
        if profiles is not None:
            lines.extend(("    profiles:", *(f"      - {profile}" for profile in profiles)))
    return "\n".join(lines) + "\n"


def _dst_cases(root: Path) -> tuple[spec.TaskContent, str]:
    content = builder.all_contents()[0]
    mode = content.modes[0]
    rendered = builder.render_task(content, mode, builder.DEFAULT_TOKEN_SEED)
    text, seats = rendered["environment/docker-compose.yaml"], spec.seats_for(content, mode)
    parsed = parse_compose(text)
    gated, dropped = seats[0], seats[-1]
    assert set(seats) <= set(parsed) and check_suite(Suite("clean", "c", seats, parsed), (), ())["ok"]
    mutated = text.replace(f"  {gated}:\n", f"  {gated}:\n    profiles:\n      - gated\n", 1)
    closed = check_suite(Suite("fault", "c", seats, parse_compose(mutated)), (), ())
    assert closed["disabled_by_profile"] == [{"seat": gated, "service": gated, "profiles": ["gated"]}]
    assert check_suite(Suite("open", "c", seats, parse_compose(mutated)), ("gated",), ())["ok"]
    task_dir = root / "tree" / spec.task_dir_name(content, mode)
    for rel in ("task.toml", "environment/docker-compose.yaml", "environment/hub/hub_config.json"):
        path = task_dir.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered[rel], encoding="utf-8")
    compose = task_dir / "environment" / "docker-compose.yaml"
    compose.write_text(mutated, encoding="utf-8")
    assert build_report((task_dir,), compose_profiles=("gated",))["ok"]
    lines = text.splitlines()
    start = lines.index(f"  {dropped}:")
    end = start + 1
    while end < len(lines) and (not lines[end] or lines[end].startswith("    ")):
        end += 1
    compose.write_text("\n".join([*lines[:start], *lines[end:]]) + "\n", encoding="utf-8")
    assert build_report((task_dir,))["suites"][0]["missing_service"] == [dropped]
    rng, names, pool = random.Random(DST_SEED), ("alpha", "bravo", "charlie", "delta"), ("gated", "ops", "debug")
    for _ in range(DST_ROUNDS):
        defined: dict[str, tuple[str, ...] | None] = {"main": None}
        for seat in names:
            if rng.randrange(4):
                defined[seat] = None if rng.randrange(2) else (rng.choice(pool),)
        targeted = (rng.choice(tuple(defined)),) if rng.randrange(2) else ()
        active = tuple(rng.sample(pool, rng.randint(0, 2)))
        got = parse_compose(_yaml_for(defined))
        expanded = set(active)
        for name in targeted:
            expanded.update(got[name].profiles or ())
        report = check_suite(Suite("model", "model.yaml", names, got), active, targeted)
        disabled = [seat for seat in names if seat in got and not _on(got[seat].profiles, expanded, seat in targeted)]
        assert [row["seat"] for row in report["disabled_by_profile"]] == disabled and report["missing_service"] == [seat for seat in names if seat not in got]
    (root / "model.yaml").write_text(_yaml_for({"alpha": ("gated",)}), encoding="utf-8")
    ext = parse_compose("services:\n  base:\n    profiles: [gated]\n  alpha:\n    extends: base\n  charlie:\n    profiles:\n      - gated\n")
    shared = check_suite(Suite("ext", "ext.yaml", ("alpha", "charlie"), ext), (), ("alpha",))
    assert _effective(ext, "alpha") == ("gated",) and shared["enabled"] == ["alpha", "charlie"]
    base, override = root / "base.yaml", root / "override.yaml"
    base.write_text(_yaml_for({"alpha": None, "bravo": ("gated",)}), encoding="utf-8")
    override.write_text(_yaml_for({"alpha": ("ops",)}), encoding="utf-8")
    merged = merge_services((load_compose(override), load_compose(base)))
    assert merged["alpha"].profiles == ("ops",) and merged["bravo"].profiles == ("gated",)
    try:
        _effective(parse_compose("services:\n  alpha:\n    extends: bravo\n  bravo:\n    extends: alpha\n"), "alpha")
    except ValueError as exc:
        assert "cycle" in str(exc)
    else:
        raise AssertionError("expected extends cycle")
    return content, mode


def _dst_cli(root: Path, content: spec.TaskContent, mode: str) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and not errors and all(flag in output for flag in ("--json", "--strict", "--out", "--compose-profile"))
    select = ("--task", content.name, "--mode", mode, "--json")
    code, output, errors = _capture(select)
    report = json.loads(output)
    assert code == 0 and not errors and output == canon(report) + "\n" and report["ok"]
    task_dir = root / "tree" / spec.task_dir_name(content, mode)
    code, output, errors = _capture((str(task_dir), "--json", "--strict"))
    assert code == 1 and not errors and json.loads(output)["missing_seats"] == 1
    assert _capture((str(task_dir), "--json"))[:2] == (0, output)
    target = root / "out" / "report.json"
    shown = _capture((str(task_dir), "--json", "--strict", "--out", str(target)))
    assert shown[:3] == (1, "", "") and target.read_text(encoding="utf-8") == output
    bad = (("--task", "not-a-real-suite"), ("--mode", "invalid"), ("--compose-profile", "Bad Profile"), ("--seat", "a"),
           (str(root / "missing"),), (str(task_dir), "--task", content.name), ("--compose", str(root / "model.yaml")),
           ("--service", "missing", "--seat", "alpha", "--compose", str(root / "model.yaml")))
    for argv in bad:
        failed = _capture(argv)
        assert failed[0] == 2 and failed[1] == "" and "error:" in failed[2], argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    content, mode = _dst_cases(root)
    _dst_cli(root, content, mode)
    args = build_parser().parse_args(())
    assert args.task is None and args.mode is None and args.out is None and not (args.strict or args.json or args.task_dirs or args.compose or args.compose_profile or args.service or args.seat)


if __name__ == "__main__":
    raise SystemExit(main())
