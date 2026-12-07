from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

from .rt_common import canon

MAX_MAKEFLAGS_CHARS = 128 * 1024
_AUTH_OPTIONS = ("--jobserver-auth", "--jobserver-fds")
_MAKE_WORD = re.compile(r"(?:\\.|[^ \t])+", re.DOTALL)
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
_FD_PAIR = re.compile(r"(-2|[0-9]{1,10}),(-2|[0-9]{1,10})")
_RECIPE_HINT = "Use $(MAKE) or prefix the recursive recipe with '+'; its wrapper must preserve both descriptors."


@dataclass(frozen=True, slots=True)
class Report:
    transport: str
    status: str
    detail: str

    @property
    def ok(self) -> bool:
        return self.status == "usable"


def _option_words(flags: str) -> Iterator[str]:
    assert len(flags) <= MAX_MAKEFLAGS_CHARS
    for match in _MAKE_WORD.finditer(flags):
        word = match[0]
        if "\\" in word:
            word = _ESCAPED.sub(r"\1", word)
        if word == "--":
            break
        yield word


def _last_auth(flags: str) -> str | None:
    auth = None
    words = _option_words(flags)
    for word in words:
        name, sep, value = word.partition("=")
        if name in _AUTH_OPTIONS:
            auth = value if sep else next(words, "")
    return auth


def _pipe(auth: str) -> Report:
    match = _FD_PAIR.fullmatch(auth)
    if match is None:
        return Report("pipe", "invalid-auth", "Expected a decimal descriptor pair R,W or fifo:PATH.")
    reader, writer = map(int, match.groups())
    if -2 in (reader, writer):
        return Report("pipe", "disabled", f"Make disabled the jobserver for this recipe. {_RECIPE_HINT}")
    if max(reader, writer) > 2**31 - 1 or reader == writer:
        return Report("pipe", "invalid-auth", "Expected two distinct descriptors within the C int range.")
    if os.name != "posix":
        return Report("pipe", "unsupported", "POSIX descriptor metadata is not available.")
    import fcntl

    identities: list[tuple[int, int]] = []
    for fd, role, direction in ((reader, "read", os.O_RDONLY), (writer, "write", os.O_WRONLY)):
        try:
            meta = os.fstat(fd)
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        except OSError as exc:
            if exc.errno == errno.EBADF:
                return Report("pipe", "closed-fd", f"The {role} descriptor {fd} is closed. {_RECIPE_HINT}")
            return Report("pipe", "probe-error", f"Cannot inspect {role} descriptor {fd}: {exc.strerror}.")
        if not stat.S_ISFIFO(meta.st_mode):
            return Report("pipe", "not-pipe", f"The {role} descriptor {fd} is open but is not a pipe.")
        if flags & getattr(os, "O_PATH", 0) or (flags & os.O_ACCMODE) not in (direction, os.O_RDWR):
            return Report("pipe", "wrong-direction", f"Descriptor {fd} does not grant {role} access.")
        identities.append((meta.st_dev, meta.st_ino))
    if sys.platform == "linux":
        if identities[0] != identities[1]:
            return Report("pipe", "unrelated-pipes", f"Descriptors {reader} and {writer} identify different pipes.")
        return Report("pipe", "usable", f"Descriptors {reader},{writer} grant read and write access to one pipe.")
    return Report("pipe", "usable", f"Pipe ends {reader},{writer} grant read and write access; pairing is not verified.")


def _fifo(path: str) -> Report:
    if not path or "\0" in path:
        return Report("fifo", "invalid-auth", "Expected a nonempty FIFO path without NUL.")
    label = ascii(path)
    try:
        if not stat.S_ISFIFO(os.stat(path).st_mode):
            return Report("fifo", "not-fifo", f"The advertised path {label} is not a FIFO.")
        try:
            allowed = os.access(path, os.R_OK | os.W_OK, effective_ids=True)
        except NotImplementedError:
            if os.getuid() != os.geteuid() or os.getgid() != os.getegid():
                return Report("fifo", "access-unverified", "Cannot check access with effective credentials.")
            allowed = os.access(path, os.R_OK | os.W_OK)
    except (FileNotFoundError, NotADirectoryError):
        return Report("fifo", "fifo-missing", f"FIFO {label} is missing. Check the recipe's filesystem view.")
    except PermissionError:
        return Report("fifo", "fifo-inaccessible", f"Permission denied inspecting FIFO {label}.")
    except OSError as exc:
        return Report("fifo", "probe-error", f"Cannot inspect FIFO {label}: {exc.strerror}.")
    if not allowed:
        return Report("fifo", "fifo-inaccessible", f"FIFO {label} requires both read and write access.")
    return Report("fifo", "usable", f"FIFO {label} grants read and write access; peer liveness is not checked.")


def build_report(makeflags: str) -> Report:
    if len(makeflags) > MAX_MAKEFLAGS_CHARS:
        return Report("unknown", "flags-too-long", "MAKEFLAGS exceeds the probe input limit.")
    auth = _last_auth(makeflags)
    if auth is None:
        return Report("none", "not-advertised", "No jobserver in MAKEFLAGS. This is normal for serial make.")
    if auth.startswith("fifo:"):
        return _fifo(auth[5:])
    return _pipe(auth)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.make_jobserver_probe",
        description="Check GNU Make jobserver access in this recipe process without taking a token.",
        epilog="Use the recipe's interpreter directly. A wrapper that closes descriptors changes the result. "
        "The probe does not measure free slots or prove that the parent make is still running.",
    )
    parser.add_argument("--makeflags", help="inspect this value instead of the inherited MAKEFLAGS")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless a usable jobserver is advertised")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to a regular file instead of stdout")
    return parser


def _write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK | os.O_NOCTTY, 0o666)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("--out must be a regular file, not a jobserver or other special file")
        stream.truncate(0)
        stream.write(text + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = build_report(os.environ.get("MAKEFLAGS", "") if args.makeflags is None else args.makeflags)
    if args.json:
        text = canon({
            "schema": 1, "ok": report.ok, "transport": report.transport,
            "status": report.status, "detail": report.detail,
        })
    else:
        text = f"jobserver {report.status} ({report.transport}): {report.detail}"
    if args.out is None:
        print(text)
    else:
        try:
            _write_report(args.out, text)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    return int(args.strict and not report.ok)


def _dst_pipes(base: Path) -> None:
    with ExitStack() as stack:
        reader, writer = os.pipe()
        stack.callback(os.close, reader)
        stack.callback(os.close, writer)
        os.set_blocking(reader, False)
        auth = f"{reader},{writer}"
        flags = f"-j4 --jobserver-auth={auth}"
        assert os.write(writer, b"+-") == 2
        assert build_report(flags).ok and not os.get_blocking(reader)
        assert os.read(reader, 8) == b"+-"
        assert build_report(flags).ok and not os.get_blocking(reader)
        try:
            os.read(reader, 1)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("the empty pipe gained a token or lost its writer")
        assert build_report(f"--jobserver-auth=-2,-2 --jobserver-fds={auth}").ok
        assert build_report(f"{flags} --jobserver-fds=-2,-2").status == "disabled"
        assert build_report(f"{flags} -- --jobserver-auth=-2,-2").ok
        assert build_report(f"-j4 -- --jobserver-auth={auth}").status == "not-advertised"
        assert build_report(f"--jobserver-auth={reader},{reader}").status == "invalid-auth"
        if sys.platform == "linux":
            assert build_report(f"--jobserver-auth={writer},{reader}").status == "wrong-direction"
            other_read, other_write = os.pipe()
            stack.callback(os.close, other_read)
            stack.callback(os.close, other_write)
            assert build_report(f"--jobserver-auth={reader},{other_write}").status == "unrelated-pipes"
        fd = stack.enter_context((base / "regular").open("wb")).fileno()
        assert build_report(f"--jobserver-auth={reader},{fd}").status == "not-pipe"
        closed = os.dup(writer)
        os.close(closed)
        assert build_report(f"--jobserver-auth={reader},{closed}").status == "closed-fd"
        assert build_report(f"--jobserver-auth={closed},{writer}").status == "closed-fd"


def _dst_flags() -> None:
    for flags in ("", "-j1", "-j4", "-j", "NAME=--jobserver-auth=0,1"):
        assert build_report(flags).status == "not-advertised"
    for auth in ("", "1", "x,y", "3,4,5", "3,-1", "2147483648,4", "3" * 100 + ",4"):
        assert build_report(f"--jobserver-auth={auth}").status == "invalid-auth"
    for auth in ("-2,-2", "-2,4", "3,-2"):
        assert build_report(f"w -j2 --jobserver-auth {auth}").status == "disabled"
    assert build_report("x" * (MAX_MAKEFLAGS_CHARS + 1)).status == "flags-too-long"
    assert build_report("--jobserver-auth=fifo:").status == "invalid-auth"


def _dst_cli(*args: str, code: int = 0) -> str:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            result = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            result = exc.code
    assert result == code, (result, err.getvalue())
    assert bool(err.getvalue()) == (code == 2)
    return out.getvalue()


def _dst_fifo_cli(base: Path) -> None:
    from unittest.mock import patch

    path = base / "job server.fifo"
    os.mkfifo(path, 0o600)
    escaped = str(path).replace("\\", "\\\\").replace(" ", "\\ ").replace("\t", "\\\t")
    flags = f"-j4 --jobserver-auth=fifo:{escaped}"
    with ExitStack() as stack:
        reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        stack.callback(os.close, reader)
        writer = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        stack.callback(os.close, writer)
        assert os.write(writer, b"XYZ") == 3
        with patch.object(os, "access", return_value=False):
            assert build_report(flags).status == "fifo-inaccessible"
        stack.enter_context(patch.dict(os.environ, {"MAKEFLAGS": f"{flags} -- PRIVATE=dst-secret"}))
        assert "--makeflags" in _dst_cli("--help")
        rendered = _dst_cli("--strict", "--json")
        report = json.loads(rendered)
        assert report["ok"] and report["transport"] == "fifo" and report["status"] == "usable"
        assert rendered == canon(report) + "\n" and "dst-secret" not in rendered
        text = _dst_cli("--strict")
        assert "usable" in text and "dst-secret" not in text
        out = base / "nested" / "report"
        for options, expected in ((("--json",), rendered), ((), text)):
            assert not _dst_cli("--strict", "--out", str(out), *options)
            assert out.read_text(encoding="utf-8") == expected
        assert not _dst_cli("--out", str(path), code=2)
        override = "--makeflags=--jobserver-auth=-2,-2"
        rejected = _dst_cli(override, "--json", "--strict", code=1)
        assert json.loads(rejected)["status"] == "disabled"
        assert _dst_cli(override, "--json") == rejected
        assert "not-advertised" in _dst_cli("--makeflags=", "--strict", code=1)
        assert os.read(reader, 64) == b"XYZ"
    assert build_report(f"--jobserver-auth=fifo:{escaped}/child").status == "fifo-missing"
    path.unlink()
    assert build_report(flags).status == "fifo-missing"
    path.touch()
    assert build_report(flags).status == "not-fifo"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        _dst_flags()
        _dst_pipes(base)
        _dst_fifo_cli(base)


if __name__ == "__main__":
    raise SystemExit(main())
