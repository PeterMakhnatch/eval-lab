from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from random import Random
from typing import Any, Literal, TypedDict
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
PREFIX = "rs-daemon-bind-"
TARGET = "/rs-daemon-bind"
NEVER_RUN = "/rs-daemon-bind-never-runs"
LABEL = "repo_suites.probe=daemon-bind-visibility"
DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_TIMEOUT_SECONDS = 120.0
MAX_ARCHIVE_BYTES = 1 << 16
MAX_INSPECT_BYTES = 1 << 16
MAX_MARKER_BYTES = 256
MAX_MOUNTS = 16
MAX_OWNED = 2
MAX_DETAIL_CHARS = 200
NONCE_RE = re.compile(r"[0-9a-f]{64}")
IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")
Status = Literal[
    "visible", "not_visible", "mismatch", "not_read_only",
    "image_missing", "connection_error", "invalid_response", "probe_error",
]
NEGATIVE: frozenset[str] = frozenset({"not_visible", "mismatch", "not_read_only"})
_UNREACHABLE = ("cannot connect to the docker daemon", "failed to connect to the docker api", "error during connect", "is the docker daemon running")
_ABSENT_SOURCE = ("bind source path does not exist", "mounts denied", "is not shared from the host")
_ABSENT_FILE = ("could not find the file", "no such container:path")
_BAD_MOUNTS = "Docker did not return a valid mount list"
_BAD_ARCHIVE = "Docker did not return a valid marker archive"
_MISMATCH = "Docker daemon read a different marker than the runner wrote"


class Report(TypedDict):
    schema: int
    status: Status
    ok: bool
    trial_dir: str
    marker: str
    marker_sha256: str
    image: str
    imported: bool
    daemon_source: str | None
    read_only: bool | None
    reason: str
    detail: str
    cleanup_unconfirmed: list[str]


class _Halt(Exception):
    def __init__(self, status: Status, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.status: Status = status
        self.reason = reason
        self.detail = detail


@dataclass
class _Session:
    timeout: float
    owned: list[tuple[str, str]] = field(default_factory=list)
    daemon_source: str | None = None
    read_only: bool | None = None


def _mount_spec(source: Path) -> str:
    assert source.is_absolute()
    buffer = io.StringIO()
    csv.writer(buffer).writerow(("type=bind", f"source={source}", f"target={TARGET}", "readonly"))
    return buffer.getvalue().removesuffix("\r\n")


def _docker(
    session: _Session, step: str, args: Sequence[str], payload: bytes = b"", owns: tuple[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    assert step and args and len(session.owned) + (owns is not None) <= MAX_OWNED
    done = None
    try:
        done = subprocess.run(["docker", *args], input=payload, capture_output=True, check=False, timeout=session.timeout)
    except subprocess.TimeoutExpired:
        pass
    except OSError as exc:
        raise _Halt("probe_error", f"Could not execute Docker CLI: {exc.strerror or 'OS error'}") from exc
    if owns is not None:
        session.owned.append(owns)
    if done is None:
        raise _Halt("connection_error", f"docker {step} timed out")
    return done


def _failure(
    step: str, done: subprocess.CompletedProcess[bytes], absent: tuple[str, ...] = (), unseen: str = "",
) -> _Halt:
    assert done.returncode != 0 and bool(absent) == bool(unseen)
    text = done.stderr.decode("utf-8", "replace")
    lowered = text.lower()
    detail = " ".join(text.split())[:MAX_DETAIL_CHARS]
    if any(pattern in lowered for pattern in _UNREACHABLE):
        return _Halt("connection_error", f"Could not reach the Docker daemon (docker {step} exit {done.returncode})", detail)
    if any(pattern in lowered for pattern in absent):
        return _Halt("not_visible", f"Docker daemon does not see the {unseen}", detail)
    if "no such image" in lowered:
        return _Halt("image_missing", "Probe image is not on the Docker daemon and is never pulled", detail)
    return _Halt("probe_error", f"docker {step} failed (exit {done.returncode})", detail)


def _create(session: _Session, name: str, ref: str, trial_dir: Path) -> None:
    args = (
        "create", "--pull", "never", "--network", "none", "--read-only", "--name", name,
        "--label", LABEL, "--mount", _mount_spec(trial_dir), ref, NEVER_RUN,
    )
    done = _docker(session, "create", args, owns=("container", name))
    if done.returncode != 0:
        raise _failure("create", done, _ABSENT_SOURCE, "runner's trial directory")


def _inspect(session: _Session, name: str) -> None:
    args = ("inspect", "--type", "container", "--format", "{{json .Mounts}}", name)
    done = _docker(session, "inspect", args)
    if done.returncode != 0:
        raise _failure("inspect", done)
    try:
        mounts = json.loads(done.stdout) if len(done.stdout) <= MAX_INSPECT_BYTES else None
    except (ValueError, RecursionError):
        mounts = None
    rows = mounts if isinstance(mounts, list) and len(mounts) <= MAX_MOUNTS else []
    matches = [row for row in rows if isinstance(row, dict) and row.get("Destination") == TARGET]
    mount = matches[0] if len(matches) == 1 else {}
    source, writable = mount.get("Source"), mount.get("RW")
    if mount.get("Type") != "bind" or not isinstance(source, str) or not isinstance(writable, bool):
        raise _Halt("invalid_response", _BAD_MOUNTS)
    session.daemon_source, session.read_only = source, not writable
    if writable:
        raise _Halt("not_read_only", "Docker daemon recorded the bind mount as writable")


def _copy(session: _Session, name: str, marker: str, payload: bytes) -> None:
    assert 0 < len(payload) <= MAX_MARKER_BYTES
    done = _docker(session, "cp", ("cp", f"{name}:{TARGET}/{marker}", "-"))
    if done.returncode != 0:
        raise _failure("cp", done, _ABSENT_FILE, "host marker in the trial directory")
    if len(done.stdout) > MAX_ARCHIVE_BYTES:
        raise _Halt("invalid_response", _BAD_ARCHIVE)
    content = None
    try:
        with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r:") as archive:
            member = archive.next()
            if member is None or not member.isfile() or member.name != marker:
                raise _Halt("invalid_response", _BAD_ARCHIVE)
            if member.size <= MAX_MARKER_BYTES:
                stream = archive.extractfile(member)
                content = stream.read(MAX_MARKER_BYTES) if stream is not None else None
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        raise _Halt("invalid_response", _BAD_ARCHIVE) from exc
    if content != payload:
        raise _Halt("mismatch", _MISMATCH)


def _observe(session: _Session, trial_dir: Path, name: str, image: str | None, payload: bytes) -> str:
    ref = f"{name}:probe" if image is None else image
    if image is None:
        done = _docker(session, "import", ("import", "-", ref), bytes(tarfile.RECORDSIZE), ("image", ref))
        if done.returncode != 0:
            raise _failure("import", done)
    _create(session, name, ref, trial_dir)
    _inspect(session, name)
    _copy(session, name, f".{name}", payload)
    return "Docker daemon read the host marker through the read-only bind mount"


def _cleanup(session: _Session, marker: Path) -> list[str]:
    assert len(session.owned) <= MAX_OWNED
    unconfirmed: list[str] = []
    for kind, name in reversed(session.owned):
        args = ("rm", "--force", "--volumes", name) if kind == "container" else ("image", "rm", name)
        try:
            done = _docker(session, f"{kind} rm", args)
        except _Halt:
            unconfirmed.append(f"{kind}:{name}")
            continue
        if done.returncode != 0 and f"no such {kind}" not in done.stderr.decode("utf-8", "replace").lower():
            unconfirmed.append(f"{kind}:{name}")
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        unconfirmed.append(f"marker:{marker.name}")
    return unconfirmed


def probe(trial_dir: Path, image: str | None = None, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Report:
    assert trial_dir.is_absolute() and 0 < timeout <= MAX_TIMEOUT_SECONDS
    assert image is None or IMAGE_RE.fullmatch(image)
    if not trial_dir.is_dir():
        raise ValueError(f"trial directory does not exist: {trial_dir}")
    nonce = secrets.token_hex(32)
    assert NONCE_RE.fullmatch(nonce)
    name = PREFIX + nonce[:16]
    marker = trial_dir / f".{name}"
    payload = f"{nonce}\n".encode("ascii")
    session = _Session(timeout)
    status: Status = "visible"
    detail = ""
    stream = marker.open("xb")
    try:
        try:
            with stream:
                stream.write(payload)
            reason = _observe(session, trial_dir, name, image, payload)
        except _Halt as halt:
            status, reason, detail = halt.status, halt.reason, halt.detail
    finally:
        unconfirmed = _cleanup(session, marker)
    return {
        "schema": SCHEMA, "status": status, "ok": status == "visible" and not unconfirmed,
        "trial_dir": str(trial_dir), "marker": marker.name, "marker_sha256": sha256(payload).hexdigest(),
        "image": f"{name}:probe" if image is None else image, "imported": image is None,
        "daemon_source": session.daemon_source, "read_only": session.read_only,
        "reason": reason, "detail": detail, "cleanup_unconfirmed": unconfirmed,
    }


def _render(report: Report) -> str:
    read_only = {True: "yes", False: "no", None: "unknown"}[report["read_only"]]
    lines = [
        f"Docker daemon bind visibility: {report['status']}",
        f"trial_dir: {report['trial_dir']}",
        f"marker: {report['marker']}",
        f"image: {report['image']} ({'imported empty image' if report['imported'] else 'local image'})",
        f"daemon_source: {report['daemon_source'] or 'unknown'}",
        f"read_only: {read_only}",
        f"cleanup_unconfirmed: {', '.join(report['cleanup_unconfirmed']) or 'none'}",
        report["reason"],
    ]
    return "\n".join(lines + ([report["detail"]] if report["detail"] else []))


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number of seconds") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(f"must be above 0 and at most {MAX_TIMEOUT_SECONDS:g}")
    return value


def _image(raw: str) -> str:
    if IMAGE_RE.fullmatch(raw) is None:
        raise argparse.ArgumentTypeError("must be a Docker image reference")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.daemon_bind_visibility",
        description="Check that the active Docker daemon sees the runner's trial directory through a read-only bind mount, without pulling an image.",
    )
    parser.add_argument("--trial-dir", type=Path, required=True, help="runner trial directory to bind-mount")
    parser.add_argument("--image", type=_image, help="local image for the probe container (default: import an empty image)")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT_SECONDS, metavar="SECONDS", help="limit for each Docker command")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the daemon does not see the marker, 2 if unknown")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = probe(Path(os.path.abspath(args.trial_dir)), args.image, args.timeout)
        text = (canon(report) if args.json else _render(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if not args.strict or report["ok"]:
        return 0
    return 1 if report["status"] in NEGATIVE else 2


_DST_FLOW = ("import", "create", "inspect", "cp")
_DST_FULL = [*_DST_FLOW, "rm", "image"]
type _Done = subprocess.CompletedProcess[bytes]


def _dst_done(code: int, out: bytes = b"", err: bytes = b"") -> _Done:
    return subprocess.CompletedProcess([], code, out, err)


def _dst_archive(name: str, content: bytes, kind: bytes = tarfile.REGTYPE) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


class _DstDaemon:
    def __init__(self, seed: int) -> None:
        self.rng = Random(seed)
        self.images: set[str] = set()
        self.containers: dict[str, tuple[str, bool]] = {}
        self.view = "shared"
        self.faults: dict[str, str | bytes] = {}
        self.writable = False
        self.sticky = False
        self.timeout = DEFAULT_TIMEOUT_SECONDS
        self.calls: list[str] = []
        self.nonce = ""

    def run(self, argv: list[str], **kwargs: Any) -> _Done:
        handlers = {
            "import": self._import, "create": self._create, "inspect": self._inspect,
            "cp": self._cp, "rm": self._rm, "image": self._image,
        }
        assert argv[0] == "docker" and argv[1] in handlers and len(argv) <= 16
        assert kwargs == {"input": kwargs["input"], "capture_output": True, "check": False, "timeout": self.timeout}
        self.calls.append(argv[1])
        fault = self.faults.get(argv[1])
        if fault == "oserror":
            raise FileNotFoundError(2, "No such file or directory", "docker")
        if fault == "unreachable":
            return _dst_done(1, err=b"failed to connect to the docker API at unix:///fixture.sock: connect: no such file or directory\n")
        if fault == "nonzero":
            return _dst_done(1, err=b"Error response from daemon: fixture fault\n")
        done = handlers[argv[1]](argv, kwargs["input"])
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return _dst_done(0, fault) if isinstance(fault, bytes) else done

    def _import(self, argv: list[str], payload: bytes) -> _Done:
        assert argv[2] == "-" and len(argv) == 4 and payload == bytes(tarfile.RECORDSIZE)
        assert argv[3] == f"{PREFIX}{self.nonce[:16]}:probe" and argv[3] not in self.images
        self.images.add(argv[3])
        return _dst_done(0, b"sha256:" + sha256(payload).hexdigest().encode() + b"\n")

    def _create(self, argv: list[str], payload: bytes) -> _Done:
        name = PREFIX + self.nonce[:16]
        assert argv[2:11] == ["--pull", "never", "--network", "none", "--read-only", "--name", name, "--label", LABEL]
        assert argv[11] == "--mount" and argv[14:] == [NEVER_RUN] and not payload
        fields = next(csv.reader([argv[12]]))
        assert fields[0] == "type=bind" and fields[2:] == [f"target={TARGET}", "readonly"]
        source = fields[1].removeprefix("source=")
        assert fields[1].startswith("source=") and os.path.isabs(source) and name not in self.containers
        if argv[13] not in self.images:
            return _dst_done(1, err=f"Error response from daemon: No such image: {argv[13]}\n".encode())
        if self.view == "absent":
            text = f'Error response from daemon: invalid mount config for type "bind": bind source path does not exist: {source}\n'
            return _dst_done(1, err=text.encode())
        self.containers[name] = (source, not self.writable)
        return _dst_done(0, name.encode() + b"\n")

    def _inspect(self, argv: list[str], payload: bytes) -> _Done:
        assert argv[2:5] == ["--type", "container", "--format"] and argv[5] == "{{json .Mounts}}" and not payload
        source, read_only = self.containers[argv[6]]
        mount = {"Type": "bind", "Source": source, "Destination": TARGET, "Mode": "", "RW": not read_only, "Propagation": "rprivate"}
        return _dst_done(0, canon([mount]).encode() + b"\n")

    def _cp(self, argv: list[str], payload: bytes) -> _Done:
        name, _, inner = argv[2].partition(":")
        marker = inner.removeprefix(TARGET + "/")
        assert argv[3:] == ["-"] and marker == f".{name}" and inner != marker and not payload
        source, read_only = self.containers[name]
        assert read_only
        if self.view == "empty":
            return _dst_done(1, err=f"Error response from daemon: Could not find the file {inner} in container {name}\n".encode())
        if self.view == "directory":
            return _dst_done(0, _dst_archive(marker, b"", tarfile.DIRTYPE))
        shadows = {"shadow": b"stale\n", "bloated": bytes(MAX_MARKER_BYTES + 1)}
        content = shadows[self.view] if self.view in shadows else (Path(source) / marker).read_bytes()
        return _dst_done(0, _dst_archive(marker, content))

    def _rm(self, argv: list[str], payload: bytes) -> _Done:
        assert argv[2:4] == ["--force", "--volumes"] and len(argv) == 5 and not payload
        if self.sticky:
            return _dst_done(1, err=b"Error response from daemon: fixture refuses removal\n")
        if argv[4] not in self.containers:
            return _dst_done(1, err=f"Error response from daemon: No such container: {argv[4]}\n".encode())
        del self.containers[argv[4]]
        return _dst_done(0, argv[4].encode() + b"\n")

    def _image(self, argv: list[str], payload: bytes) -> _Done:
        assert argv[2] == "rm" and len(argv) == 4 and argv[3].startswith(PREFIX) and not payload
        if self.sticky:
            return _dst_done(1, err=b"Error response from daemon: conflict: fixture refuses removal\n")
        if argv[3] not in self.images:
            return _dst_done(1, err=f"Error response from daemon: No such image: {argv[3]}\n".encode())
        self.images.remove(argv[3])
        return _dst_done(0, f"Untagged: {argv[3]}\n".encode())

    def cli(self, *args: str, nonce: str | None = None) -> tuple[int, str, str]:
        self.nonce = f"{self.rng.getrandbits(256):064x}" if nonce is None else nonce
        self.calls = []
        stdout, stderr = io.StringIO(), io.StringIO()
        patches = patch.object(subprocess, "run", side_effect=self.run), patch.object(secrets, "token_hex", return_value=self.nonce)
        with patches[0], patches[1], redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = main(args)
            except SystemExit as exc:
                assert isinstance(exc.code, int)
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def settled(self, trial: Path, images: frozenset[str] = frozenset()) -> None:
        assert not self.containers and self.images == images
        assert not any(trial.iterdir())


def _dst_report(daemon: _DstDaemon, trial: Path, extra: tuple[str, ...], status: Status, steps: list[str]) -> dict[str, Any]:
    images = frozenset(daemon.images)
    data: dict[str, Any] = {}
    for strict in (False, True):
        args = ("--trial-dir", str(trial), "--json", *extra, *(("--strict",) if strict else ()))
        code, raw, errors = daemon.cli(*args)
        expected = 0 if not strict or status == "visible" else 1 if status in NEGATIVE else 2
        assert code == expected and not errors, (status, code, raw, errors)
        data = json.loads(raw)
        payload = f"{daemon.nonce}\n".encode()
        assert raw == canon(data) + "\n" and data["schema"] == SCHEMA and data["status"] == status
        assert data["ok"] == (status == "visible") and data["cleanup_unconfirmed"] == [] and data["reason"]
        assert data["trial_dir"] == str(trial) and data["marker"] == f".{PREFIX}{daemon.nonce[:16]}"
        assert data["marker_sha256"] == sha256(payload).hexdigest() and daemon.nonce not in raw
        assert daemon.calls == steps, (status, daemon.calls)
        daemon.settled(trial, images)
    return data


def _dst_views(daemon: _DstDaemon, trial: Path) -> None:
    data = _dst_report(daemon, trial, (), "visible", _DST_FULL)
    assert data["imported"] and data["read_only"] is True and data["daemon_source"] == str(trial)
    assert data["image"] == f"{data['marker'][1:]}:probe" and not data["detail"]
    for view, status, steps in (
        ("absent", "not_visible", ["import", "create", "rm", "image"]),
        ("empty", "not_visible", _DST_FULL),
        ("shadow", "mismatch", _DST_FULL),
        ("bloated", "mismatch", _DST_FULL),
        ("directory", "invalid_response", _DST_FULL),
    ):
        daemon.view = view
        data = _dst_report(daemon, trial, (), status, steps)
        assert (data["daemon_source"] is None) == (view == "absent") and bool(data["detail"]) == (status == "not_visible")
    daemon.view = "shared"
    daemon.writable = True
    data = _dst_report(daemon, trial, (), "not_read_only", ["import", "create", "inspect", "rm", "image"])
    assert data["read_only"] is False and data["daemon_source"] == str(trial)
    daemon.writable = False
    daemon.images = {"fixture/base:1"}
    data = _dst_report(daemon, trial, ("--image", "fixture/base:1"), "visible", ["create", "inspect", "cp", "rm"])
    assert not data["imported"] and data["image"] == "fixture/base:1" and data["read_only"] is True
    data = _dst_report(daemon, trial, ("--image", "fixture/absent:1"), "image_missing", ["create", "rm"])
    assert "fixture/absent:1" in data["detail"] and data["read_only"] is None
    daemon.images = set()


def _dst_faults(daemon: _DstDaemon, trial: Path) -> None:
    kinds: dict[str, Status] = {
        "timeout": "connection_error", "unreachable": "connection_error",
        "nonzero": "probe_error", "oserror": "probe_error",
    }
    cases: list[tuple[str, str | bytes, Status]] = [
        (step, kind, status) for step in _DST_FLOW for kind, status in kinds.items()
    ]
    mount = {"Type": "bind", "Source": str(trial), "Destination": TARGET, "RW": False}
    variants = ([mount, mount], [{**mount, "RW": "false"}], [{**mount, "Type": "volume"}], [mount] * (MAX_MOUNTS + 1))
    replies = (b"\xff", b"null", b"[]", bytes(MAX_INSPECT_BYTES + 1), *(canon(rows).encode() for rows in variants))
    cases.extend(("inspect", raw, "invalid_response") for raw in replies)
    archives = (b"", b"\x00garbage", bytes(MAX_ARCHIVE_BYTES + 1), _dst_archive("other", b"x"))
    cases.extend(("cp", raw, "invalid_response") for raw in archives)
    assert len(cases) == 28
    daemon.rng.shuffle(cases)
    for step, fault, status in cases:
        index = _DST_FLOW.index(step)
        sent = fault != "oserror"
        steps = [*_DST_FLOW[: index + 1]]
        steps += ["rm"] if index > 1 or (index == 1 and sent) else []
        steps += ["image"] if index > 0 or sent else []
        daemon.faults = {step: fault}
        _dst_report(daemon, trial, (), status, steps)
    daemon.faults = {}


def _dst_cleanup(daemon: _DstDaemon, trial: Path) -> None:
    for sticky, faults, kept in (
        (True, {}, ("container", "image")),
        (False, {"rm": "timeout"}, ("container",)),
        (False, {"image": "unreachable"}, ("image",)),
        (False, {"rm": "oserror"}, ("container",)),
    ):
        for strict in (False, True):
            daemon.sticky, daemon.faults = sticky, dict(faults)
            code, raw, errors = daemon.cli("--trial-dir", str(trial), "--json", *(("--strict",) if strict else ()))
            data = json.loads(raw)
            name = PREFIX + daemon.nonce[:16]
            names = {"container": name, "image": f"{name}:probe"}
            assert code == (2 if strict else 0) and not errors and daemon.calls == _DST_FULL
            assert data["status"] == "visible" and not data["ok"]
            assert data["cleanup_unconfirmed"] == [f"{kind}:{names[kind]}" for kind in kept]
            assert set(daemon.containers) <= {name} and daemon.images <= {names["image"]}
            daemon.containers.clear()
            daemon.images.clear()
            daemon.settled(trial)
    daemon.sticky, daemon.faults = False, {}


def _dst_usage(daemon: _DstDaemon, trial: Path) -> None:
    code, raw, errors = daemon.cli("--help")
    assert code == 0 and not errors and not daemon.calls
    assert all(flag in raw for flag in ("--trial-dir", "--image", "--timeout", "--json", "--strict", "--out"))
    blocker = trial.parent / "not-a-directory"
    blocker.write_bytes(b"")
    base = ("--trial-dir", str(trial))
    rejected = [(), ("--trial-dir", str(trial / "absent")), ("--trial-dir", str(blocker)), ("--json",)]
    rejected += [(*base, "--timeout", value) for value in ("0", "-1", "nan", "inf", "121", "soon")]
    rejected += [(*base, f"--image={value}") for value in ("", "-x", "a b", "x" * 256)]
    for args in rejected:
        code, raw, errors = daemon.cli(*args, "--strict")
        assert code == 2 and not raw and "error:" in errors and not daemon.calls, args
        daemon.settled(trial)
    nonce = f"{daemon.rng.getrandbits(256):064x}"
    taken = trial / f".{PREFIX}{nonce[:16]}"
    taken.write_bytes(b"other writer")
    code, raw, errors = daemon.cli(*base, "--json", "--strict", nonce=nonce)
    assert code == 2 and not raw and "error:" in errors and not daemon.calls
    assert taken.read_bytes() == b"other writer"
    taken.unlink()


def _dst_cli(daemon: _DstDaemon, trial: Path) -> None:
    odd = trial.parent / 'odd, "quoted" dir'
    odd.mkdir()
    data = _dst_report(daemon, odd, (), "visible", _DST_FULL)
    assert data["daemon_source"] == str(odd)
    code, raw, errors = daemon.cli("--trial-dir", os.path.relpath(trial), "--json", "--strict")
    assert code == 0 and not errors and json.loads(raw)["trial_dir"] == str(trial)
    daemon.timeout = 3.5
    out = trial.parent / "reports" / "bind.txt"
    code, raw, errors = daemon.cli("--trial-dir", str(trial), "--timeout", "3.5", "--out", str(out))
    assert code == 0 and not errors and out.read_bytes() == raw.encode("utf-8")
    lines = raw.splitlines()
    assert lines[0] == "Docker daemon bind visibility: visible" and f"trial_dir: {trial}" in lines
    assert "read_only: yes" in lines and "cleanup_unconfirmed: none" in lines and daemon.nonce not in raw
    daemon.view = "empty"
    code, raw, errors = daemon.cli("--trial-dir", str(trial), "--timeout", "3.5", "--strict", "--out", str(out))
    assert code == 1 and not errors and out.read_bytes() == raw.encode("utf-8")
    assert raw.startswith("Docker daemon bind visibility: not_visible\n") and "Could not find the file" in raw
    daemon.view, daemon.timeout = "shared", DEFAULT_TIMEOUT_SECONDS
    daemon.settled(trial)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    daemon = _DstDaemon(seed=40961)
    with tempfile.TemporaryDirectory(prefix="rs-daemon-bind-dst-", dir=root) as raw:
        trial = Path(os.path.abspath(raw)) / "trial"
        trial.mkdir()
        _dst_views(daemon, trial)
        _dst_faults(daemon, trial)
        _dst_cleanup(daemon, trial)
        _dst_usage(daemon, trial)
        _dst_cli(daemon, trial)
    args = build_parser().parse_args(("--trial-dir", "trial"))
    assert args.trial_dir == Path("trial") and args.image is None and args.out is None
    assert args.timeout == DEFAULT_TIMEOUT_SECONDS and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
