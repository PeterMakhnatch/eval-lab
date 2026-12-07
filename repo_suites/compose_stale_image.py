from __future__ import annotations

import argparse
import io
import json
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

MAX_CONTAINERS = 256
CONTAINER_FORMAT = (
    '[{{json .State.Status}},'
    '{{json (index .Config.Labels "com.docker.compose.project")}},'
    '{{json (index .Config.Labels "com.docker.compose.service")}},'
    '{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '{{json .Name}},{{json .Config.Image}},{{json .Image}}]'
)
_CONTAINER_ID = re.compile(r"[0-9a-fA-F]{64}")
_IMAGE_ID = re.compile(r"sha256:[0-9a-fA-F]{64}")
_DIGEST_REFERENCE = re.compile(
    r"[^@\s]+@(?:sha256:[0-9a-fA-F]{64}|sha384:[0-9a-fA-F]{96}|sha512:[0-9a-fA-F]{128})"
)
_NONRUNNING_STATES = frozenset({"created", "paused", "restarting", "removing", "exited", "dead"})


def _discover(project: str | None, service: str | None) -> list[str]:
    args = ["ps", "--no-trunc", "--filter", "status=running"]
    for label, value in (("com.docker.compose.project", project), ("com.docker.compose.service", service)):
        suffix = "" if value is None else f"={value}"
        args.extend(("--filter", f"label={label}{suffix}"))
    args.extend(("--last", str(MAX_CONTAINERS + 1), "--format", "{{.ID}}"))
    ids = _docker(*args).splitlines()
    if len(ids) > MAX_CONTAINERS:
        raise ValueError(f"Docker inventory exceeds {MAX_CONTAINERS} containers")
    if any(not _CONTAINER_ID.fullmatch(cid) for cid in ids):
        raise ValueError("Docker ps returned a malformed container ID")
    if len({cid.lower() for cid in ids}) != len(ids):
        raise ValueError("Docker ps returned duplicate container IDs")
    return ids


def _inspect_container(cid: str, project: str | None, service: str | None) -> dict[str, str] | None:
    row = {
        "project": "",
        "service": "",
        "container_id": cid,
        "name": "",
        "reference": "",
        "running_image_id": "",
        "local_image_id": "",
        "status": "unknown",
        "error": "",
    }
    try:
        data = json.loads(_docker("container", "inspect", "--format", CONTAINER_FORMAT, "--", cid))
    except ValueError as exc:
        row["error"] = f"container inspect: {exc}"
        return row
    if not isinstance(data, list) or len(data) != 7:
        row["error"] = "container inspect returned malformed metadata"
        return row
    state, project_label, service_label, oneoff, name, reference, running = data
    if isinstance(state, str) and state in _NONRUNNING_STATES:
        return None
    if isinstance(oneoff, str) and oneoff.lower() == "true":
        return None
    for key, value in (("project", project_label), ("service", service_label), ("reference", reference)):
        if isinstance(value, str):
            row[key] = value
    if isinstance(name, str):
        row["name"] = name.removeprefix("/")
    if isinstance(running, str) and _IMAGE_ID.fullmatch(running):
        row["running_image_id"] = running
    if project is not None and row["project"] and row["project"] != project:
        return None
    if service is not None and row["service"] and row["service"] != service:
        return None
    if state != "running" or (oneoff is not None and not isinstance(oneoff, str)):
        row["error"] = "container inspect returned malformed state or oneoff label"
    elif not row["project"] or not row["service"]:
        row["error"] = "container inspect returned missing or malformed Compose labels"
    elif not row["name"] or "/" in row["name"] or any(c.isspace() for c in row["name"]):
        row["error"] = "container inspect returned a malformed name"
        row["name"] = ""
    elif not row["reference"] or any(c.isspace() for c in row["reference"]):
        row["error"] = "container inspect returned a malformed image reference"
        row["reference"] = ""
    elif not row["running_image_id"]:
        row["error"] = "container inspect returned a malformed running image ID"
    return row


def _pinned(reference: str) -> bool:
    return bool(
        _CONTAINER_ID.fullmatch(reference)
        or _IMAGE_ID.fullmatch(reference)
        or _DIGEST_REFERENCE.fullmatch(reference)
    )


def _inspect_image(reference: str) -> tuple[str, str]:
    try:
        image_id = _docker("image", "inspect", "--format", "{{.Id}}", "--", reference)
    except ValueError as exc:
        return "", f"image inspect: {exc}"
    if not _IMAGE_ID.fullmatch(image_id):
        return "", "image inspect returned a malformed local image ID"
    return image_id, ""


def _audit(project: str | None, service: str | None) -> dict[str, Any]:
    rows: list[dict[str, str]] = []
    counts = dict.fromkeys(("current", "stale", "pinned", "unknown"), 0)
    images: dict[str, tuple[str, str]] = {}
    for cid in _discover(project, service):
        row = _inspect_container(cid, project, service)
        if row is None:
            continue
        reference = row["reference"]
        if not row["error"] and _pinned(reference):
            row["status"] = "pinned"
        elif not row["error"]:
            if reference not in images:
                images[reference] = _inspect_image(reference)
            row["local_image_id"], row["error"] = images[reference]
            if not row["error"]:
                same_id = (
                    row["running_image_id"].lower() == row["local_image_id"].lower()
                )
                row["status"] = "current" if same_id else "stale"
        counts[row["status"]] += 1
        rows.append(row)
    rows.sort(key=lambda row: (row["project"], row["service"], row["name"], row["container_id"]))
    return {
        "schema_version": 1,
        "ok": counts["stale"] == counts["unknown"] == 0,
        "containers": rows,
        "counts": counts,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.compose_stale_image",
        description="Compare running Compose containers with their local image tags. Never pull or restart.",
    )
    parser.add_argument("--project", type=_label_value, help="only this Compose project (default: all)")
    parser.add_argument("--service", type=_label_value, help="only this Compose service (default: all)")
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for stale or unknown images")
    parser.add_argument("--out", type=Path, help="also write the printed report to this file")
    return parser


def _label_value(value: str) -> str:
    if not value or len(value) > 255 or not value.isprintable() or value != value.strip():
        raise argparse.ArgumentTypeError("expected a nonempty Compose label of at most 255 characters")
    return value


def _docker(*args: str) -> str:
    try:
        result = subprocess.run(
            ("docker", *args), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=10, check=True, encoding="utf-8", errors="replace",
        )
    except subprocess.CalledProcessError as exc:
        detail = " ".join((exc.stderr or "").strip()[:512].splitlines())
        raise ValueError(f"docker {args[0]} exited {exc.returncode}: {detail or 'no diagnostic'}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"docker {args[0]} timed out after 10 seconds") from exc
    except OSError as exc:
        raise ValueError(f"cannot run docker: {exc}") from exc
    return result.stdout.strip()


def _format_text(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = ["Compose images: " + ", ".join(
        f"{counts[key]} {key}" for key in ("current", "stale", "pinned", "unknown")
    )]
    for row in report["containers"]:
        owner = f"{row['project'] or '?'}/{row['service'] or '?'}"
        name = row["name"] or row["container_id"]
        line = f"{row['status']} {owner} {name}  {row['reference']}"
        if row["status"] == "stale":
            line += f"  running={row['running_image_id']}  local={row['local_image_id']}"
        if row["error"]:
            line += f"  {row['error']}"
        lines.append(line.rstrip())
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = _audit(args.project, args.service)
        text = (canon(report) if args.json else _format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return int(args.strict and not report["ok"])


def _dst_image_id(number: int) -> str:
    return f"sha256:{number:064x}"


class _DstDocker:
    def __init__(self) -> None:
        current, old = _dst_image_id(101), _dst_image_id(102)
        digest = f"repo/pinned@{_dst_image_id(103)}"
        self.rows = {
            f"{number:064x}": (state, project, service, oneoff, f"/{name}", ref, image)
            for number, state, project, service, oneoff, name, ref, image in (
                (1, "running", "alpha", "web", "False", "alpha-web-z", "repo/web:dev", current),
                (2, "running", "alpha", "web", "False", "alpha-web-a", "repo/web:dev", old),
                (3, "running", "alpha", "digest", "False", "alpha-digest", digest, old),
                (4, "running", "alpha", "raw", "False", "alpha-raw", old, old),
                (5, "running", "alpha", "missing", "False", "alpha-missing-a", "repo/missing:dev", old),
                (6, "running", "alpha", "missing", "False", "alpha-missing-b", "repo/missing:dev", current),
                (7, "exited", "alpha", "skip", "False", "alpha-stopped", "repo/stopped:dev", old),
                (8, "running", "alpha", "skip", "tRuE", "alpha-oneoff", "repo/oneoff:dev", old),
                (9, "running", "beta", "web", "False", "beta-web", "repo/web:dev", current),
                (10, "running", "alphax", "web", "False", "alphax-web", "repo/web:dev", current),
                (11, "running", "alpha", "web2", None, "alpha-web2", "repo/web:dev", current),
                (12, "running", "alpha", "invalid", "False", "alpha-invalid", "repo/invalid:dev", old),
                (13, "running", "alpha", "fault", "False", "alpha-fault", "repo/fault:dev", old),
            )
        }
        self.images = {"repo/web:dev": current, "repo/invalid:dev": "not-an-image-id", "repo/missing:dev": None}
        self.calls: list[tuple[str, ...]] = []
        self.rng = random.Random(0xC057A1E)
        self.discovery: str | None = None
        self.selection: tuple[str | None, str | None] = (None, None)

    def _ps(self, args: tuple[str, ...]) -> str:
        project, service = self.selection
        filters = {"status=running"}
        for label, value in (("project", project), ("service", service)):
            prefix = f"label=com.docker.compose.{label}"
            filters.add(prefix if value is None else f"{prefix}={value}")
        assert args.count("--no-trunc") == 1
        options = tuple(arg for arg in args if arg != "--no-trunc")
        assert len(options) == 10
        pairs = set(zip(options[::2], options[1::2], strict=True))
        assert pairs == {("--format", "{{.ID}}"), ("--last", str(MAX_CONTAINERS + 1))} | {
            ("--filter", value) for value in filters
        }
        if self.discovery is not None:
            return self.discovery
        ids = [cid for cid, row in self.rows.items() if (project is None or row[1] == project)
               and (service is None or row[2] == service)]
        self.rng.shuffle(ids)
        return "\n".join(ids)

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        if args[0] == "ps":
            return self._ps(args[1:])
        if args[:2] == ("container", "inspect"):
            assert args[:-1] == ("container", "inspect", "--format", CONTAINER_FORMAT, "--")
            assert args[-1] in self.rows
            if args[-1] == f"{13:064x}":
                raise ValueError("simulated inspection fault")
            return json.dumps(self.rows[args[-1]])
        assert args[:-1] == ("image", "inspect", "--format", "{{.Id}}", "--")
        assert args[-1] in self.images
        result = self.images[args[-1]]
        if result is None:
            raise ValueError("simulated missing image")
        return result


def _dst_capture(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(list(args))
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert isinstance(code, int)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_full(fake: _DstDocker, root: Path) -> None:
    code, text, errors = _dst_capture("--json")
    assert code == 0 and not errors
    report = json.loads(text)
    assert report["schema_version"] == 1 and report["ok"] is False
    assert report["counts"] == {"current": 4, "stale": 1, "pinned": 2, "unknown": 4}
    rows = report["containers"]
    keys = [(row["project"], row["service"], row["name"], row["container_id"]) for row in rows]
    assert keys == sorted(keys)
    by_number = {int(row["container_id"], 16): row for row in rows}
    expected = {1: "current", 2: "stale", 3: "pinned", 4: "pinned", 5: "unknown", 6: "unknown",
                9: "current", 10: "current", 11: "current", 12: "unknown", 13: "unknown"}
    assert len(rows) == len(by_number) and {n: row["status"] for n, row in by_number.items()} == expected
    for number in (1, 2, 3, 4, 5, 6, 9, 10, 11, 12):
        row, fixture = by_number[number], fake.rows[f"{number:064x}"]
        assert (row["project"], row["service"], row["name"], row["reference"], row["running_image_id"]) == (
            fixture[1], fixture[2], fixture[4][1:], fixture[5], fixture[6]
        )
    for number in (1, 2, 9, 10, 11):
        assert by_number[number]["local_image_id"] == _dst_image_id(101)
    for number in (5, 6, 12, 13):
        assert by_number[number]["error"] and not by_number[number]["local_image_id"]
    assert sorted(call[-1] for call in fake.calls if call[:2] == ("image", "inspect")) == sorted(fake.images)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        target = Path(tmp) / "nested" / "audit.json"
        code, repeated, errors = _dst_capture("--json", "--strict", "--out", str(target))
        assert code == 1 and not errors and repeated == text
        assert target.read_text(encoding="utf-8") == text and text.endswith("\n")
        code, human, errors = _dst_capture("--out", str(target))
        assert code == 0 and not errors and "stale" in human.lower() and "web" in human
        assert target.read_text(encoding="utf-8") == human and human.endswith("\n")


def _dst_selection(fake: _DstDocker) -> None:
    cases = (
        ("alpha", "web", (1, 2), 1),
        (None, "web", (1, 2, 9, 10), 1),
        ("beta", None, (9,), 0),
        ("alpha", "web2", (11,), 0),
        ("alpha", "missing", (5, 6), 1),
        ("alph", None, (), 0),
    )
    for project, service, expected, exit_code in cases:
        fake.selection = project, service
        args = ["--json", "--strict"]
        if project is not None:
            args.extend(("--project", project))
        if service is not None:
            args.extend(("--service", service))
        code, text, errors = _dst_capture(*args)
        assert code == exit_code and not errors
        report = json.loads(text)
        assert tuple(sorted(int(row["container_id"], 16) for row in report["containers"])) == expected
        assert report["ok"] is (exit_code == 0)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    fake = _DstDocker()
    with patch.object(sys.modules[__name__], "_docker", fake):
        _dst_full(fake, root)
        _dst_selection(fake)
        fake.selection = None, None
        fake.rows.clear()
        code, text, errors = _dst_capture("--json", "--strict")
        assert code == 0 and not errors
        assert json.loads(text) == {"schema_version": 1, "ok": True, "containers": [],
                                    "counts": {"current": 0, "stale": 0, "pinned": 0, "unknown": 0}}
        cid = f"{1:064x}"
        for discovery in (
            "\n".join(f"{n:064x}" for n in range(MAX_CONTAINERS + 1)),
            f"{cid}\n{cid}",
            f"{cid}\nnot-a-full-id",
        ):
            fake.discovery = discovery
            before = len(fake.calls)
            code, text, errors = _dst_capture("--json")
            assert code == 2 and not text and errors
            assert len(fake.calls) == before + 1 and fake.calls[-1][0] == "ps"
        before = len(fake.calls)
        code, text, errors = _dst_capture("--help")
        assert code == 0 and not errors and len(fake.calls) == before
        assert all(option in text for option in ("--project", "--service", "--strict", "--json", "--out"))
    for fault in (subprocess.TimeoutExpired("docker", 1), FileNotFoundError("docker unavailable")):
        with patch.object(subprocess, "run", side_effect=fault) as runner:
            code, text, errors = _dst_capture("--json")
        assert code == 2 and not text and errors and "Traceback" not in errors
        assert runner.call_count == 1 and tuple(runner.call_args.args[0][:2]) == ("docker", "ps")


if __name__ == "__main__":
    raise SystemExit(main())
