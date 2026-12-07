from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, cast

from .rt_common import SEED_EMAIL, SEED_NAME, ZERO_SHA, canon, git_env, run_git
from .rt_http import Handler, run_cgi
from .spec import MODES

SCHEMA = 1
DEFAULT_REF = "refs/heads/probe/receive-hook"
DEFAULT_SEAT = "probe"
DEFAULT_MODE = "team"
RECEIVE_PATH = "/repo.git/git-receive-pack"
REQUEST_TYPE = "application/x-git-receive-pack-request"
MAX_PKT_LINES = 256
MAX_RECEIPT_BYTES = 64 << 10
MAX_RECEIPT_LINES = 128
MAX_OUTPUT_BYTES = 1 << 20
MAX_REF_CHARS = 240
SEAT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
OID_RE = re.compile(r"[0-9a-f]{40}\Z")
FAULTS = (
    "none", "no-hook", "silent-hook", "wrong-ref", "wrong-seat",
    "reject", "hooks-off", "cgi-crash", "cgi-garbled",
)
Runner = Callable[[list[str], dict[str, str], BinaryIO], BinaryIO]


def _seat(raw: str) -> str:
    if SEAT_RE.match(raw) is None:
        raise argparse.ArgumentTypeError("must match [A-Za-z0-9._-]{1,64}")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.receive_hook_probe",
        description=(
            "Push one commit through the hub's Git receive path in a disposable repository "
            "and require a pre-receive hook receipt naming the pushed ref."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--ref", default=DEFAULT_REF, help=f"ref to create (default: {DEFAULT_REF})")
    parser.add_argument("--seat", type=_seat, default=DEFAULT_SEAT, help="REMOTE_USER for the push")
    parser.add_argument("--mode", choices=MODES, default=DEFAULT_MODE, help="hub mode for receive-pack config")
    parser.add_argument("--scratch", type=Path, help="parent directory for the disposable repository")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the receipt and ref update are proven")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _git(cwd: Path | None, *args: str, data: bytes | None = None) -> bytes:
    env = git_env(SEED_NAME, SEED_EMAIL)
    return run_git(args, cwd=cwd, env=env, data=data, timeout=30.0).stdout


def _validate(ref: str, seat: str) -> None:
    if SEAT_RE.match(seat) is None:
        raise ValueError(f"invalid seat: {seat!r}")
    if not ref.startswith("refs/") or len(ref) > MAX_REF_CHARS or any(ch.isspace() or ch == "\0" for ch in ref):
        raise ValueError(f"invalid ref: {ref!r}")
    proc = run_git(["check-ref-format", ref], env=git_env(SEED_NAME, SEED_EMAIL), timeout=30.0, check=False)
    if proc.returncode != 0:
        raise ValueError(f"invalid ref: {ref!r}")


def _pkt(payload: bytes) -> bytes:
    assert 0 < len(payload) <= 65516
    return b"%04x" % (len(payload) + 4) + payload


def _request(work: Path, ref: str) -> tuple[str, bytes]:
    _git(None, "init", "-q", "--template=", "--object-format=sha1", "--initial-branch=main", str(work))
    blob = _git(work, "hash-object", "-w", "--stdin", data=b"receive hook probe\n").decode("ascii").strip()
    tree = _git(work, "mktree", data=f"100644 blob {blob}\tPROBE\n".encode("ascii")).decode("ascii").strip()
    commit = _git(work, "commit-tree", tree, "-m", "receive hook probe").decode("ascii").strip()
    assert OID_RE.match(commit) is not None, commit
    pack = _git(work, "pack-objects", "--stdout", "--revs", "-q", data=f"{commit}\n".encode("ascii"))
    assert pack.startswith(b"PACK")
    command = f"{ZERO_SHA} {commit} {ref}\0report-status\n".encode()
    return commit, _pkt(command) + b"0000" + pack


def _hook_script(receipt: Path, fault: str) -> str:
    target = shlex.quote(str(receipt))
    seat = "intruder" if fault == "wrong-seat" else '"$REMOTE_USER"'
    if fault == "wrong-ref":
        feed = f"cat >/dev/null\nprintf 'update %s %s refs/heads/decoy\\n' {ZERO_SHA} {ZERO_SHA}\n"
    else:
        feed = "sed 's/^/update /'\n"
    body = (
        "printf 'hook pre-receive\\n'\n"
        f"printf 'seat %s\\n' {seat}\n"
        "if [ -n \"$GIT_QUARANTINE_PATH\" ]; then printf 'quarantine yes\\n'; "
        "else printf 'quarantine no\\n'; fi\n"
        f"{feed}"
    )
    if fault == "silent-hook":
        return "#!/bin/sh\ncat >/dev/null\nexit 0\n"
    tail = "exit 1\n" if fault == "reject" else "exit 0\n"
    return f"#!/bin/sh\n{{\n{body}}} > {target}\n{tail}"


def _install(state: Path, bare: Path, fault: str) -> Path:
    hooks = state / "hooks"
    hooks.mkdir(parents=True)
    receipt = state / "receipt.txt"
    if fault != "no-hook":
        hook = hooks / "pre-receive"
        hook.write_text(_hook_script(receipt, fault), encoding="utf-8", newline="\n")
        hook.chmod(0o755)
    bare.parent.mkdir(parents=True)
    _git(None, "init", "-q", "--bare", "--template=", "--object-format=sha1", str(bare))
    return receipt


def _hub_view(state: Path, bare: Path, mode: str) -> Handler:
    assert mode in MODES and bare.name == "repo.git"
    core = SimpleNamespace(
        state_dir=state, bare=bare, cfg={"mode": mode},
        hook_state=state / "hook_state.json", spool=state / "push_spool.jsonl",
    )
    view = SimpleNamespace(
        core=core, command="POST", client_address=("127.0.0.1", 0),
        headers={"Content-Type": REQUEST_TYPE},
    )
    return cast(Handler, view)


def _crash(argv: list[str], env: dict[str, str], body: BinaryIO) -> BinaryIO:
    assert argv and env and body
    raise RuntimeError("injected cgi crash")


def _garbled(argv: list[str], env: dict[str, str], body: BinaryIO) -> BinaryIO:
    run_cgi(argv, env, body).close()
    return BytesIO(b"Status: 200 OK\r\nContent-Type: text/plain\r\n")


def _hooks_off(argv: list[str], env: dict[str, str], body: BinaryIO) -> BinaryIO:
    assert argv[-1] == "http-backend"
    return run_cgi([*argv[:-1], "-c", "core.hooksPath=/dev/null", argv[-1]], env, body)


def _runner(fault: str) -> Runner:
    assert fault in FAULTS
    runners: dict[str, Runner] = {"cgi-crash": _crash, "cgi-garbled": _garbled, "hooks-off": _hooks_off}
    return runners.get(fault, run_cgi)


def _pkt_lines(data: bytes) -> list[str]:
    lines: list[str] = []
    offset = 0
    for _ in range(MAX_PKT_LINES):
        if offset + 4 > len(data):
            return lines
        try:
            size = int(data[offset:offset + 4], 16)
        except ValueError:
            return [*lines, "<malformed>"]
        if size == 0:
            return lines
        if size < 4 or offset + size > len(data):
            return [*lines, "<malformed>"]
        lines.append(data[offset + 4:offset + size].decode("utf-8", "replace").rstrip("\n"))
        offset += size
    return [*lines, "<truncated>"]


def _parse_cgi(raw: bytes) -> tuple[int | None, list[str]]:
    cut, sep = (raw.find(b"\r\n\r\n"), 4) if b"\r\n\r\n" in raw else (raw.find(b"\n\n"), 2)
    if cut < 0:
        return None, []
    status = 200
    for line in raw[:cut].decode("latin-1").splitlines()[:MAX_PKT_LINES]:
        name, _, value = line.partition(":")
        words = value.split()
        if name.strip().lower() == "status":
            if not words or not words[0].isdigit():
                return None, []
            status = int(words[0])
    return status, _pkt_lines(raw[cut + sep:])


def _push(view: Handler, seat: str, payload: bytes, runner: Runner) -> tuple[int | None, list[str], str | None]:
    with tempfile.TemporaryFile() as body:
        body.write(payload)
        env = Handler.cgi_env(view, RECEIVE_PATH, "", seat, body)
        argv = Handler.cgi_argv(view, seat)
        assert env["REMOTE_USER"] == seat and argv[-1] == "http-backend"
        try:
            output = runner(argv, env, body)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return None, [], type(exc).__name__
    with output:
        raw = output.read(MAX_OUTPUT_BYTES + 1)
    if len(raw) > MAX_OUTPUT_BYTES:
        return None, [], "output_too_large"
    status, lines = _parse_cgi(raw)
    return status, lines, None if status is not None else "unparseable"


def _ref_status(lines: Sequence[str], ref: str) -> tuple[str | None, str | None, str | None]:
    unpack = next((line[7:] for line in lines if line.startswith("unpack ")), None)
    for line in lines:
        verdict, _, rest = line.partition(" ")
        name, _, reason = rest.partition(" ")
        if verdict in ("ok", "ng") and name == ref:
            return unpack, verdict, reason or None
    return unpack, None, None


def _read_receipt(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        data = handle.read(MAX_RECEIPT_BYTES + 1)
    receipt: dict[str, Any] = {"hook": None, "seat": None, "quarantine": None, "updates": [], "malformed": 0}
    lines = data[:MAX_RECEIPT_BYTES].decode("utf-8", "replace").splitlines()
    receipt["malformed"] = int(len(data) > MAX_RECEIPT_BYTES) + max(0, len(lines) - MAX_RECEIPT_LINES)
    for line in lines[:MAX_RECEIPT_LINES]:
        key, _, value = line.partition(" ")
        parts = value.split(" ")
        if key in ("hook", "seat", "quarantine") and receipt[key] is None:
            receipt[key] = value
        elif key == "update" and len(parts) == 3 and all(OID_RE.match(oid) for oid in parts[:2]):
            receipt["updates"].append({"old": parts[0], "new": parts[1], "ref": parts[2]})
        else:
            receipt["malformed"] += 1
    return receipt


def _receipt_findings(receipt: dict[str, Any], ref: str, seat: str, commit: str) -> set[str]:
    found: set[str] = set()
    if receipt["hook"] != "pre-receive":
        found.add("receipt_wrong_hook")
    if receipt["seat"] != seat:
        found.add("receipt_seat_mismatch")
    if receipt["quarantine"] != "yes":
        found.add("receipt_not_quarantined")
    if receipt["malformed"]:
        found.add("receipt_malformed")
    named = [update for update in receipt["updates"] if update["ref"] == ref]
    if not named:
        found.add("receipt_ref_missing")
    elif named != [{"old": ZERO_SHA, "new": commit, "ref": ref}]:
        found.add("receipt_sha_mismatch")
    return found


def _findings(report: dict[str, Any]) -> list[str]:
    found: set[str] = set()
    if report["cgi_error"] is not None:
        found.add("cgi_failed")
    else:
        if report["http_status"] != 200:
            found.add("http_status")
        if report["unpack"] != "ok":
            found.add("unpack_not_ok")
        if report["ref_status"] != "ok":
            found.add("ref_rejected")
    if report["receipt"] is None:
        found.add("receipt_missing")
    else:
        found |= _receipt_findings(report["receipt"], report["ref"], report["seat"], report["pushed"])
    if report["ref_after"] != report["pushed"]:
        found.add("ref_not_updated")
    return sorted(found)


def _ref_after(bare: Path, ref: str) -> str | None:
    proc = run_git(
        ["--git-dir", str(bare), "show-ref", "--verify", "--hash", ref],
        env=git_env(SEED_NAME, SEED_EMAIL), timeout=30.0, check=False,
    )
    value = proc.stdout.decode("ascii", "replace").strip()
    return value if proc.returncode == 0 and OID_RE.match(value) else None


def probe(root: Path, ref: str, seat: str, mode: str, fault: str = "none") -> dict[str, Any]:
    assert isinstance(root, Path) and mode in MODES and fault in FAULTS
    _validate(ref, seat)
    root.mkdir(parents=True, exist_ok=True)
    assert not any(root.iterdir()), root
    state, bare = root / "state", root / "git" / "repo.git"
    commit, payload = _request(root / "work", ref)
    receipt_path = _install(state, bare, fault)
    status, lines, cgi_error = _push(_hub_view(state, bare, mode), seat, payload, _runner(fault))
    unpack, ref_status, ref_reason = _ref_status(lines, ref)
    report: dict[str, Any] = {
        "schema": SCHEMA, "ref": ref, "seat": seat, "mode": mode, "fault": fault, "pushed": commit,
        "http_status": status, "cgi_error": cgi_error, "unpack": unpack,
        "ref_status": ref_status, "ref_reason": ref_reason,
        "receipt": _read_receipt(receipt_path), "ref_after": _ref_after(bare, ref),
    }
    report["findings"] = _findings(report)
    report["ok"] = not report["findings"]
    assert report["ok"] is (report["ref_after"] == commit and report["receipt"] is not None and not report["findings"])
    return report


def format_text(report: dict[str, Any]) -> str:
    verdict = "ok" if report["ok"] else "FAIL"
    findings = ",".join(report["findings"]) or "none"
    return (
        f"receive-hook-probe {verdict}: ref={report['ref']} seat={report['seat']} mode={report['mode']} "
        f"http={report['http_status']} ref_status={report['ref_status']} "
        f"receipt={'present' if report['receipt'] is not None else 'missing'} findings={findings}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-receive-hook-", dir=args.scratch) as temporary:
            report = probe(Path(temporary) / "probe", args.ref, args.seat, args.mode)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


DST_FAULTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("none", ()),
    ("no-hook", ("receipt_missing",)),
    ("silent-hook", ("receipt_missing",)),
    ("wrong-ref", ("receipt_ref_missing",)),
    ("wrong-seat", ("receipt_seat_mismatch",)),
    ("reject", ("ref_not_updated", "ref_rejected")),
    ("hooks-off", ("receipt_missing",)),
    ("cgi-crash", ("cgi_failed", "receipt_missing", "ref_not_updated")),
    ("cgi-garbled", ("cgi_failed",)),
)


def _dst_invoke(*args: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_parsers() -> None:
    assert _pkt_lines(b"000eunpack ok\n0017ok refs/heads/main\n0000") == ["unpack ok", "ok refs/heads/main"]
    assert _pkt_lines(b"zzzz") == ["<malformed>"]
    assert _pkt_lines(b"0003") == ["<malformed>"]
    assert _pkt_lines(b"0010short") == ["<malformed>"]
    assert _pkt_lines(b"0005x" * (MAX_PKT_LINES + 1))[-1] == "<truncated>"
    assert _parse_cgi(b"no separator") == (None, [])
    assert _parse_cgi(b"Status: abc\r\n\r\n") == (None, [])
    assert _parse_cgi(b"Status: 403 Forbidden\n\n0000") == (403, [])
    assert _ref_status(["unpack ok", "ng refs/heads/x hook declined"], "refs/heads/x") == ("ok", "ng", "hook declined")
    assert _ref_status(["unpack ok"], "refs/heads/x") == ("ok", None, None)
    for ref, seat in (("main", "s"), ("refs/heads/a..b", "s"), ("refs/heads/a b", "s"), (DEFAULT_REF, "bad seat")):
        try:
            _validate(ref, seat)
        except ValueError:
            continue
        raise AssertionError((ref, seat))


def _dst_faults(root: Path) -> dict[str, Any]:
    baseline: dict[str, Any] = {}
    for index, (fault, expected) in enumerate(DST_FAULTS):
        report = probe(root / f"fault-{index}", DEFAULT_REF, DEFAULT_SEAT, DEFAULT_MODE, fault)
        assert tuple(report["findings"]) == expected, (fault, report)
        assert report["ok"] is (not expected) and report["fault"] == fault
        if fault == "none":
            baseline = report
    assert baseline["ok"] and baseline["ref_after"] == baseline["pushed"]
    assert baseline["receipt"]["updates"] == [{"old": ZERO_SHA, "new": baseline["pushed"], "ref": DEFAULT_REF}]
    assert baseline["receipt"]["quarantine"] == "yes" and baseline["receipt"]["seat"] == DEFAULT_SEAT
    repeat = probe(root / "repeat", DEFAULT_REF, DEFAULT_SEAT, DEFAULT_MODE)
    assert canon(repeat) == canon(baseline)
    assert str(root) not in canon(baseline)
    own = probe(root / "silent-own", "refs/heads/seats/alpha", "alpha", "silent")
    assert own["ok"], own
    other = probe(root / "silent-other", "refs/heads/seats/beta", "alpha", "silent")
    assert not other["ok"] and "ref_rejected" in other["findings"] and "ref_not_updated" in other["findings"]
    return baseline


def _dst_cli(root: Path, baseline: dict[str, Any]) -> None:
    code, help_text, errors = _dst_invoke("--help")
    assert code == 0 and not errors
    assert all(flag in help_text for flag in ("--ref", "--seat", "--mode", "--scratch", "--json", "--strict", "--out"))
    scratch = root / "scratch"
    scratch.mkdir()
    code, output, errors = _dst_invoke("--json", "--strict", "--scratch", str(scratch))
    assert code == 0 and not errors and output == canon(baseline) + "\n"
    assert not any(scratch.iterdir())
    code, text, errors = _dst_invoke("--scratch", str(scratch))
    assert code == 0 and not errors and text.startswith("receive-hook-probe ok:") and "findings=none" in text
    out = root / "nested" / "report.json"
    failing = ("--mode", "silent", "--seat", "alpha", "--ref", "refs/heads/seats/beta", "--json")
    assert _dst_invoke(*failing, "--strict", "--out", str(out)) == (1, "", "")
    report = json.loads(out.read_text(encoding="utf-8"))
    assert out.read_text(encoding="utf-8") == canon(report) + "\n" and not report["ok"]
    code, output, errors = _dst_invoke(*failing)
    assert code == 0 and not errors and json.loads(output) == report
    for bad in (("--seat", "a b"), ("--mode", "loud"), ("--ref", "main"), ("--ref", "refs/heads/x..y"), ("--bogus",)):
        code, output, errors = _dst_invoke(*bad)
        assert code == 2 and not output and "error:" in errors and "Traceback" not in errors, bad
    code, output, errors = _dst_invoke("--scratch", str(root / "absent" / "dir"))
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_parsers()
    with tempfile.TemporaryDirectory(prefix="receive-hook-probe-", dir=root) as temporary:
        base = Path(temporary).resolve()
        baseline = _dst_faults(base)
        _dst_cli(base, baseline)


if __name__ == "__main__":
    raise SystemExit(main())
