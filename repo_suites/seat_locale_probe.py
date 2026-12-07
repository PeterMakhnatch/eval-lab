from __future__ import annotations

import argparse
import json
import locale
import math
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict
from unittest.mock import patch

from . import seat_dns_probe
from .rt_common import canon

MAX_REPLY_BYTES = 128 << 10
MAX_VALUE_CHARS = 512
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 5.0
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
CATEGORIES = ("LC_CTYPE", "LC_COLLATE", "LC_TIME", "LC_NUMERIC", "LC_MONETARY", "LC_MESSAGES")
SEAT_PROBE = f"limit = {MAX_VALUE_CHARS}\n" + """\
import json
import locale
import os
import sys

assert 1 <= len(sys.argv) - 1 <= 6


def clean(raw):
    if raw is None:
        return None
    return raw if len(raw) <= limit else raw[:limit - 3] + "..."


rows = []
for name in sys.argv[1:]:
    source = "default"
    raw = None
    for variable in ("LC_ALL", name, "LANG"):
        if os.environ.get(variable):
            source, raw = variable, os.environ[variable]
            break
    try:
        resolved = locale.setlocale(getattr(locale, name), "")
        status = "ok"
    except locale.Error:
        resolved, status = None, "setlocale_failed"
    rows.append({"category": name, "source": source, "value": clean(raw),
                 "resolved": clean(resolved), "status": status})
print(json.dumps({"categories": rows}, ensure_ascii=True, separators=(",", ":")))
"""


class Seat(NamedTuple):
    name: str
    child: tuple[str, ...]


class CategoryResult(TypedDict):
    category: str
    source: str
    value: str | None
    resolved: str | None
    status: str


class SeatResult(TypedDict):
    seat: str
    status: str
    categories: list[CategoryResult]


LOCAL_SEAT = Seat("local", (sys.executable,))


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 60]") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 60]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_locale_probe",
        description="Resolve each seat's effective locale settings with locale.setlocale(category, '').",
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error. "
        "For direct local invocation, start the CLI with PYTHONCOERCECLOCALE=0 to preserve the original LC_CTYPE; "
        "remote workers preserve seat settings without intervention.",
        allow_abbrev=False,
    )
    parser.add_argument("--task-dir", type=Path, help="generated task directory containing task.toml")
    parser.add_argument("--project", help="running Docker Compose project for --task-dir")
    parser.add_argument("--category", choices=CATEGORIES, help="probe one category instead of all standard POSIX categories")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per seat, in (0, 60]")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every locale resolves")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _compose_seats(task_dir: Path, project: str) -> list[Seat]:
    if not PROJECT_RE.fullmatch(project):
        raise ValueError("expected a Docker Compose project name")
    compose = (task_dir / "environment" / "docker-compose.yaml").resolve(strict=True)
    seats = []
    for name in seat_dns_probe._seats(task_dir):
        child = (
            "docker", "compose", "--project-name", project, "-f", str(compose),
            "exec", "-T", "-e", "PYTHONCOERCECLOCALE=0", "-e", "PYTHONPATH=", name, "python3",
        )
        seats.append(Seat(name, child))
    return seats


def _select_seats(task_dir: Path | None, project: str | None) -> list[Seat]:
    if task_dir is None and project is None:
        return [LOCAL_SEAT]
    if task_dir is None or project is None:
        raise ValueError("--task-dir and --project must be used together")
    return _compose_seats(task_dir, project)


def _clean_reply_text(raw: str) -> str:
    if raw.isascii() and len(raw) <= MAX_VALUE_CHARS:
        return raw
    text = raw.encode("utf-8", "backslashreplace").decode("utf-8")
    return text if len(text) <= MAX_VALUE_CHARS else text[: MAX_VALUE_CHARS - 3] + "..."


def _category(raw: Any, name: str) -> CategoryResult | None:
    if not isinstance(raw, dict) or set(raw) != {"category", "source", "value", "resolved", "status"}:
        return None
    if raw["category"] != name or raw["source"] not in ("LC_ALL", name, "LANG", "default"):
        return None
    value, resolved, status = raw["value"], raw["resolved"], raw["status"]
    if raw["source"] == "default":
        if value is not None:
            return None
    elif not isinstance(value, str) or not value:
        return None
    if status == "ok":
        if not isinstance(resolved, str) or not resolved:
            return None
    elif status == "setlocale_failed":
        if resolved is not None:
            return None
    else:
        return None
    return {
        "category": name,
        "source": raw["source"],
        "value": None if value is None else _clean_reply_text(value),
        "resolved": None if resolved is None else _clean_reply_text(resolved),
        "status": status,
    }


def _decode(raw: bytes, names: Sequence[str]) -> list[CategoryResult] | None:
    if len(raw) > MAX_REPLY_BYTES:
        return None
    try:
        reply = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(reply, dict) or set(reply) != {"categories"} or not isinstance(reply["categories"], list):
        return None
    if len(reply["categories"]) != len(names):
        return None
    rows = []
    for item, name in zip(reply["categories"], names, strict=True):
        row = _category(item, name)
        if row is None:
            return None
        rows.append(row)
    return rows


def probe_seat(seat: Seat, names: Sequence[str], timeout: float) -> SeatResult:
    assert 1 <= len(names) <= len(CATEGORIES) and all(name in CATEGORIES for name in names)
    argv = [*seat.child, "-P", "-S", "-c", SEAT_PROBE, *names]
    env = {**os.environ, "PYTHONCOERCECLOCALE": "0", "PYTHONPATH": ""} if seat == LOCAL_SEAT else None
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, timeout=timeout, check=False, start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return {"seat": seat.name, "status": "timeout", "categories": []}
    except OSError:
        return {"seat": seat.name, "status": "exec_error", "categories": []}
    if done.returncode != 0:
        return {"seat": seat.name, "status": "exec_error", "categories": []}
    rows = _decode(done.stdout, names)
    if rows is None:
        return {"seat": seat.name, "status": "invalid_reply", "categories": []}
    status = "ok" if all(row["status"] == "ok" for row in rows) else "setlocale_failed"
    return {"seat": seat.name, "status": status, "categories": rows}


def build_report(
    seats: Sequence[Seat], names: Sequence[str] = CATEGORIES, timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    if not 1 <= len(seats) <= seat_dns_probe.MAX_SEATS or len({seat.child for seat in seats}) != len(seats):
        raise ValueError(f"expected 1..{seat_dns_probe.MAX_SEATS} distinct seats")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"expected a positive timeout of at most {MAX_TIMEOUT} seconds")
    if not 1 <= len(names) <= len(CATEGORIES) or any(name not in CATEGORIES for name in names):
        raise ValueError("invalid locale category selection")
    rows = [probe_seat(seat, names, timeout) for seat in seats]
    return {"ok": all(row["status"] == "ok" for row in rows), "seats": rows}


def _show(value: str | None) -> str:
    return "-" if value is None else ascii(value)


def format_text(report: Mapping[str, Any]) -> str:
    lines = []
    for seat in report["seats"]:
        lines.append(f"{ascii(seat['seat'])}: {seat['status']}")
        for row in seat["categories"]:
            lines.append(
                f"  {row['category']}: {row['status']} source={row['source']} "
                f"value={_show(row['value'])} resolved={_show(row['resolved'])}"
            )
    return "\n".join(lines)


def _execute(args: argparse.Namespace) -> int:
    seats = _select_seats(args.task_dir, args.project)
    names = (args.category,) if args.category else CATEGORIES
    report = build_report(seats, names, args.timeout)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_locale_call(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_locale_local(environment: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    with patch.dict(os.environ, environment, clear=True):
        code, output, errors = _dst_locale_call(("--category", "LC_TIME", "--json", "--strict"))
    assert not errors
    report = json.loads(output)
    assert output == canon(report) + "\n"
    return code, report


def _dst_locale_check(environment: Mapping[str, str], source: str, value: str | None, status: str) -> None:
    code, report = _dst_locale_local(environment)
    assert code == int(status != "ok") and report["ok"] == (status == "ok")
    assert len(report["seats"]) == 1
    seat = report["seats"][0]
    assert seat["seat"] == "local" and seat["status"] == status
    assert len(seat["categories"]) == 1
    row = seat["categories"][0]
    assert row["category"] == "LC_TIME" and row["source"] == source
    assert row["value"] == value and row["status"] == status
    if status == "setlocale_failed":
        assert row["resolved"] is None
    else:
        assert isinstance(row["resolved"], str) and row["resolved"]


def _dst_compose_call(
    task: Path,
    cases: Mapping[str, object],
    flags: Sequence[str],
) -> tuple[int, str]:
    real_run = subprocess.run
    calls: list[str] = []

    def fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[:2] == ["docker", "compose"] and "exec" in argv
        found = [seat for seat in cases if seat in argv]
        assert len(found) == 1 and found[0] not in calls
        seat = found[0]
        calls.append(seat)
        case = cases[seat]
        if isinstance(case, BaseException):
            raise case
        if isinstance(case, bytes):
            return subprocess.CompletedProcess(argv, 0, stdout=case)
        assert isinstance(case, Mapping)
        position = argv.index(seat)
        command = list(argv[position + 1:])
        assert command and command[0] == "python3"
        command[0] = sys.executable
        assert len(argv[:position]) <= 20
        environment = dict(case)
        for i in range(position):
            if argv[i] == "-e":
                key, value = argv[i + 1].split("=", 1)
                environment[key] = value
        kwargs["env"] = environment
        return real_run(command, **kwargs)

    args = [
        "--task-dir", str(task), "--project", "locale-dst", "--timeout", "3",
        "--category", "LC_CTYPE", *flags,
    ]
    with patch.object(subprocess, "run", side_effect=fake_run):
        code, output, errors = _dst_locale_call(args)
    assert calls == sorted(cases) and not errors
    return code, output


def _dst_compose_rows(output: str) -> None:
    report = json.loads(output)
    assert output == canon(report) + "\n" and not report["ok"]
    rows = {row["seat"]: row for row in report["seats"]}
    expected = {
        "seat-ok": "ok", "seat-locale": "setlocale_failed", "seat-exec": "exec_error",
        "seat-timeout": "timeout", "seat-reply": "invalid_reply",
    }
    assert {seat: row["status"] for seat, row in rows.items()} == expected
    good = rows["seat-ok"]["categories"][0]
    bad = rows["seat-locale"]["categories"][0]
    assert (good["source"], good["value"], good["resolved"], good["status"]) == ("LC_ALL", "C", "C", "ok")
    assert (bad["source"], bad["value"], bad["resolved"], bad["status"]) == (
        "LC_CTYPE", "dst-bad-time", None, "setlocale_failed",
    )
    for seat in ("seat-exec", "seat-timeout", "seat-reply"):
        assert rows[seat]["categories"] == []
    assert "dst-shadowed-time" not in output and "dst-shadowed-lang" not in output


def _dst_compose(root: Path) -> None:
    cases = {
        "seat-ok": {"LC_ALL": "C", "LC_CTYPE": "dst-shadowed-time", "LANG": "dst-shadowed-lang"},
        "seat-locale": {"LC_CTYPE": "dst-bad-time", "LANG": "C"},
        "seat-exec": FileNotFoundError("docker"),
        "seat-timeout": subprocess.TimeoutExpired("docker", 3),
        "seat-reply": b"not a worker reply",
    }
    for seed in (0, 7, 42):
        items = list(cases.items())
        random.Random(seed).shuffle(items)
        ordered = dict(items)
        task = root / f"compose {seed}"
        (task / "environment").mkdir(parents=True)
        (task / "environment" / "docker-compose.yaml").write_text("services:\n", encoding="utf-8")
        (task / "task.toml").write_text("".join(f"[agents.{seat}]\n" for seat in ordered), encoding="utf-8")
        if seed == 0:
            code, output = _dst_compose_call(task, ordered, ("--json",))
            assert code == 0
            _dst_compose_rows(output)
        elif seed == 7:
            destination = root / "nested" / "report.json"
            flags = ("--json", "--strict", "--out", str(destination))
            code, output = _dst_compose_call(task, ordered, flags)
            assert code == 1 and output == ""
            _dst_compose_rows(destination.read_text(encoding="utf-8"))
        else:
            code, output = _dst_compose_call(task, ordered, ("--strict",))
            assert code == 1
            for seat, status in (("seat-ok", "ok"), ("seat-locale", "setlocale_failed")):
                assert seat in output and status in output
            assert "source=LC_ALL value='C'" in output
            assert "source=LC_CTYPE value='dst-bad-time'" in output
            assert "dst-shadowed-time" not in output and "dst-shadowed-lang" not in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="seat-locale-dst-") as raw:
        scratch = Path(raw)
        before = locale.setlocale(locale.LC_ALL)
        _dst_locale_check({}, "default", None, "ok")
        _dst_locale_check({"LC_TIME": "dst-bad-time", "LANG": "C"}, "LC_TIME", "dst-bad-time", "setlocale_failed")
        _dst_locale_check({"LANG": "dst-bad-lang"}, "LANG", "dst-bad-lang", "setlocale_failed")
        _dst_locale_check(
            {"LC_ALL": "dst-bad-all", "LC_TIME": "C", "LANG": "C"},
            "LC_ALL", "dst-bad-all", "setlocale_failed",
        )
        _dst_locale_check(
            {"LC_ALL": "C", "LC_TIME": "dst-shadowed-time", "LANG": "dst-shadowed-lang"},
            "LC_ALL", "C", "ok",
        )
        _dst_locale_check({"LC_ALL": "", "LC_TIME": "", "LANG": "C"}, "LANG", "C", "ok")
        with patch.dict(os.environ, {"LC_TIME": "dst-bad-time", "LANG": "C"}, clear=True):
            code, output, errors = _dst_locale_call(["--strict"])
        assert code == 1 and not errors
        assert "LC_TIME: setlocale_failed source=LC_TIME value='dst-bad-time'" in output
        assert "LC_NUMERIC: ok source=LANG value='C'" in output
        code, output, errors = _dst_locale_call(["--help"])
        assert code == 0 and not errors and "--category" in output and "--task-dir" in output
        for argv in (("--not-a-real-option",), ("--category", "LC_ALL"), ("--timeout", "nan"), ("--project", "no-task")):
            code, output, errors = _dst_locale_call(argv)
            assert code == 2 and not output and "error:" in errors
        _dst_compose(scratch)
        assert locale.setlocale(locale.LC_ALL) == before


if __name__ == "__main__":
    raise SystemExit(main())
