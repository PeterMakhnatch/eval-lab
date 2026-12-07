from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import signal
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 120.0
REAP_SECONDS = 2.0
MAX_SEATS = 64
MAX_CONFIG_ENTRIES = 4096
MAX_CONFIG_BYTES = 1 << 20
MAX_CARRIED = 256
GIT = ("git", "-c", "core.hooksPath=/dev/null")
CONFIG_READ = ("config", "-z", "--list", "--show-scope")
PROBE_MESSAGE = "seat commit signing probe"
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
CARRIED_KEY = re.compile(r"commit\.gpgsign|gpg\.(?:(?:openpgp|x509|ssh)\.)?[a-z]+|(?:user|author|committer)\.[a-z]+")
SIGNATURE = re.compile(rb"^gpgsig(?:-sha256)? ", re.M)
FORMATS = ("openpgp", "ssh", "x509")
REPO_ENV = frozenset((
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX",
))
INTERACTIVE_ENV = frozenset(("GPG_TTY", "DISPLAY", "WAYLAND_DISPLAY", "SSH_ASKPASS", "GIT_ASKPASS"))
SIGNING_MARKERS = (
    (b"invalid value for 'gpg.format'", "format_invalid"), (b"cannot exec ", "program_missing"),
    (b"cannot run ", "program_missing"), (b"needs to be set for ssh signing", "key_unset"),
    (b"needs to be configured", "key_unset"), (b"No secret key", "no_secret_key"),
    (b"secret key not available", "no_secret_key"), (b"No private key found", "no_secret_key"),
    (b"Couldn't load public key", "key_unreadable"), (b"Unusable secret key", "key_unusable"),
    (b"Inappropriate ioctl for device", "pinentry_unavailable"), (b"No pinentry", "pinentry_unavailable"),
    (b"cannot open '/dev/tty'", "pinentry_unavailable"), (b"can't open /dev/tty", "pinentry_unavailable"),
    (b"Operation cancelled", "pinentry_unavailable"), (b"PINENTRY_LAUNCHED", "pinentry_unavailable"),
    (b"incorrect passphrase", "passphrase_required"), (b"Bad passphrase", "passphrase_required"),
    (b"failed to sign the data", "program_failed"),
)
COMMIT_MARKERS = (
    (b"Please tell me who you are", "identity_missing"), (b"auto-detection is disabled", "identity_missing"),
    (b"unable to auto-detect", "identity_missing"), (b"empty ident name", "identity_missing"),
    (b"invalid value for", "config_invalid"), (b"bad boolean config value", "config_invalid"),
    (b"bad config", "config_invalid"), (b"unable to parse", "config_invalid"),
)
OK_REASONS = frozenset(("signed_ok", "unsigned_ok"))
REASONS = OK_REASONS | frozenset((
    "signing_failure", "commit_failure", "unsigned_commit", "missing_dir", "config_unreadable", "config_changed",
    "disposable_repo_failed", "git_timeout", "git_unavailable"))
CAUSES = frozenset(("none", "unknown", "signing_timeout", *(cause for _, cause in (*SIGNING_MARKERS, *COMMIT_MARKERS))))
ATTEMPTS = frozenset(("ok", "failed", "timeout", "skipped"))
DST_SEEDS = tuple(range(48))

Runner = Callable[[Sequence[str], Path, Mapping[str, str], float], subprocess.CompletedProcess[bytes]]
ConfigEntry = tuple[str, str, bytes]
Seat = tuple[str, Path]


def _timeout(raw: str) -> float:
    with suppress(ValueError):
        if 0 < float(raw) <= MAX_TIMEOUT:
            return float(raw)
    raise argparse.ArgumentTypeError("timeout must be a number in (0, 120]")


def _seat(raw: str) -> Seat:
    label, sep, directory = raw.partition("=")
    if not sep or not directory or LABEL.fullmatch(label) is None:
        raise argparse.ArgumentTypeError("seat must be LABEL=DIR with LABEL matching [A-Za-z0-9][A-Za-z0-9._-]*")
    return label, Path(directory).absolute()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_commit_signing",
        description="Reproduce a noninteractive seat commit in a disposable repository with the seat's "
        "effective signing and identity settings and, when it fails, retry it with --no-gpg-sign to tell "
        "signing failures from other commit failures. Git config is read, never written; signatures are "
        "not verified; names, email addresses and key ids are not printed.",
    )
    parser.add_argument("--seat", action="append", type=_seat, default=[], metavar="LABEL=DIR",
                        help="seat label and Git work directory; repeatable, default seat=CWD")
    parser.add_argument("--require-signed", action="store_true", help="fail seats whose commit succeeds unsigned")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help="timeout per Git command in (0, 120], default 10")
    parser.add_argument("--scratch", type=Path, metavar="DIR", help="existing parent directory for disposable repositories")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any seat fails")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _run(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    with subprocess.Popen(
        list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=REAP_SECONDS)
            raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)


def _parse_config(raw: bytes) -> list[ConfigEntry] | None:
    parts = raw.split(b"\0")
    if len(raw) > MAX_CONFIG_BYTES or len(parts) > 2 * MAX_CONFIG_ENTRIES + 1 or parts[-1] or len(parts) % 2 != 1:
        return None
    entries: list[ConfigEntry] = []
    for index in range(0, len(parts) - 1, 2):
        key, sep, value = parts[index + 1].partition(b"\n")
        entries.append((parts[index].decode("ascii", "replace"), key.decode("utf-8", "replace"), value if sep else b"true"))
    return entries


def _read_config(cwd: Path, env: Mapping[str, str], timeout: float, runner: Runner) -> tuple[list[ConfigEntry], str] | None:
    proc = runner((*GIT, *CONFIG_READ), cwd, {**env, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}, timeout)
    entries = _parse_config(proc.stdout) if proc.returncode == 0 else None
    return None if entries is None else (entries, hashlib.sha256(proc.stdout).hexdigest())


def _carried(entries: Sequence[ConfigEntry]) -> list[tuple[str, bytes]]:
    return [(key, value) for scope, key, value in entries if scope != "command" and CARRIED_KEY.fullmatch(key)]


def _settings(entries: Sequence[ConfigEntry]) -> dict[str, Any]:
    requested, signing_format = False, FORMATS[0]
    for _, key, value in entries:
        if key == "commit.gpgsign":
            text = value.strip().lower()
            requested = text in (b"true", b"yes", b"on") or (text.isdigit() and int(text) != 0)
        elif key == "gpg.format":
            name = value.decode("ascii", "replace")
            signing_format = name if name in FORMATS else "invalid"
    return {"signing_requested": requested, "format": signing_format,
            "carried_keys": sorted({key for key, _ in _carried(entries)})}


def _probe_env(env: Mapping[str, str], entries: Sequence[ConfigEntry]) -> dict[str, str] | None:
    count, carried = env.get("GIT_CONFIG_COUNT", "").strip() or "0", _carried(entries)
    if not count.isdigit() or int(count) > MAX_CARRIED or len(carried) > MAX_CARRIED:
        return None
    result = {
        key: value for key, value in env.items()
        if key not in REPO_ENV | INTERACTIVE_ENV and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    for index, (key, value) in enumerate(carried):
        result[f"GIT_CONFIG_KEY_{index}"] = key
        result[f"GIT_CONFIG_VALUE_{index}"] = value.decode("utf-8", "surrogateescape")
    for index in range(int(count)):
        for part in ("KEY", "VALUE"):
            result[f"GIT_CONFIG_{part}_{index + len(carried)}"] = env[f"GIT_CONFIG_{part}_{index}"]
    result.update(GIT_CONFIG_COUNT=str(int(count) + len(carried)), GIT_TERMINAL_PROMPT="0",
                  SSH_ASKPASS_REQUIRE="never", LC_ALL="C")
    return result


def _cause(stderr: bytes, markers: Sequence[tuple[bytes, str]]) -> str:
    return next((cause for marker, cause in markers if marker in stderr), "unknown")


def _attempt(repo: Path, env: Mapping[str, str], timeout: float, runner: Runner, flags: Sequence[str]) -> tuple[str, bytes]:
    if runner((*GIT, "init", "-q", "--template=", str(repo)), repo.parent, env, timeout).returncode != 0:
        return "setup", b""
    try:
        proc = runner((*GIT, "commit", "-q", "--allow-empty", *flags, "-m", PROBE_MESSAGE), repo, env, timeout)
    except subprocess.TimeoutExpired:
        return "timeout", b""
    return ("ok" if proc.returncode == 0 else "failed"), proc.stderr


def _diagnose(
    signed: Path, unsigned: Path, env: Mapping[str, str], entries: Sequence[ConfigEntry], timeout: float, runner: Runner
) -> dict[str, Any]:
    probe = _probe_env(env, entries)
    if probe is None:
        return {"reason": "config_unreadable"}
    signed_env = {**probe, "GIT_DIR": str(signed / ".git"), "GIT_WORK_TREE": str(signed)}
    retry_env = {**probe, "GIT_DIR": str(unsigned / ".git"), "GIT_WORK_TREE": str(unsigned)}
    status, stderr = _attempt(signed, signed_env, timeout, runner, ())
    if status == "setup":
        return {"reason": "disposable_repo_failed"}
    if status == "ok":
        proc = runner((*GIT, "cat-file", "commit", "HEAD"), signed, signed_env, timeout)
        if proc.returncode != 0:
            return {"reason": "disposable_repo_failed", "signed_attempt": status}
        has_signature = SIGNATURE.search(proc.stdout.partition(b"\n\n")[0]) is not None
        return {"reason": "signed_ok" if has_signature else "unsigned_ok", "signed_attempt": status}
    retry, retry_stderr = _attempt(unsigned, retry_env, timeout, runner, ("--no-gpg-sign",))
    if retry == "setup":
        return {"reason": "disposable_repo_failed", "signed_attempt": status}
    facts = {"signed_attempt": status, "unsigned_retry": retry}
    if retry == "ok":
        cause = "signing_timeout" if status == "timeout" else _cause(stderr, SIGNING_MARKERS)
        return facts | {"reason": "signing_failure", "cause": cause}
    if retry == "timeout":
        return facts | {"reason": "git_timeout"}
    return facts | {"reason": "commit_failure", "cause": _cause(retry_stderr, COMMIT_MARKERS)}


def _row(seat: Seat, reason: str, **facts: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "seat": seat[0], "dir": str(seat[1]), "ok": reason in OK_REASONS, "reason": reason, "cause": "none",
        "signing_requested": None, "format": "unknown", "carried_keys": [], "signed_attempt": "skipped",
        "unsigned_retry": "skipped", "config_unchanged": None,
    }
    assert facts.keys() < row.keys() and not facts.keys() & {"seat", "dir", "ok", "reason"}, facts
    row |= facts
    assert reason in REASONS and row["cause"] in CAUSES and {row["signed_attempt"], row["unsigned_retry"]} <= ATTEMPTS
    return row


def _probe_seat(
    seat: Seat, env: Mapping[str, str], timeout: float, runner: Runner, root: Path, require_signed: bool
) -> dict[str, Any]:
    label, directory = seat
    if not directory.is_dir():
        return _row(seat, "missing_dir")
    facts: dict[str, Any] = {}
    try:
        before = _read_config(directory, env, timeout, runner)
        if before is None:
            return _row(seat, "config_unreadable")
        facts = _settings(before[0])
        repos = (root / f"{label}-signed", root / f"{label}-unsigned")
        outcome = _diagnose(*repos, env, before[0], timeout, runner)
        after = _read_config(directory, env, timeout, runner)
    except subprocess.TimeoutExpired:
        return _row(seat, "git_timeout", **facts)
    except OSError:
        return _row(seat, "git_unavailable", **facts)
    reason = outcome.pop("reason")
    unchanged = after is not None and after[1] == before[1]
    if not unchanged:
        reason = "config_changed"
    elif reason == "unsigned_ok" and require_signed:
        reason = "unsigned_commit"
    return _row(seat, reason, **facts, **outcome, config_unchanged=unchanged)


def build_report(
    seats: Sequence[Seat], env: Mapping[str, str], timeout: float = DEFAULT_TIMEOUT, runner: Runner = _run,
    scratch: Path | None = None, require_signed: bool = False,
) -> dict[str, Any]:
    assert 0 < len(seats) <= MAX_SEATS and 0 < timeout <= MAX_TIMEOUT
    assert len({label for label, _ in seats}) == len(seats)
    with tempfile.TemporaryDirectory(prefix="seat-commit-signing-", dir=scratch, ignore_cleanup_errors=True) as raw:
        rows = [_probe_seat(seat, env, timeout, runner, Path(raw), require_signed) for seat in seats]
    failed = sum(not row["ok"] for row in rows)
    return {"schema": SCHEMA, "ok": failed == 0, "seat_count": len(rows), "failed_seats": failed,
            "signing_failures": sum(row["reason"] == "signing_failure" for row in rows),
            "require_signed": require_signed, "seats": rows}


def format_text(report: Mapping[str, Any]) -> str:
    known = {None: "unknown", True: "yes", False: "no"}
    lines = [f"Seat commit signing: {'PASS' if report['ok'] else 'FAIL'} ({report['seat_count']} seats, "
             f"{report['failed_seats']} failed, {report['signing_failures']} signing failures)"]
    for row in report["seats"]:
        lines.append(
            f"{row['seat']}: {row['reason']} (cause={row['cause']}, signing requested={known[row['signing_requested']]}, "
            f"format={row['format']}, signed attempt={row['signed_attempt']}, unsigned retry={row['unsigned_retry']}, "
            f"config unchanged={known[row['config_unchanged']]})"
        )
    return "\n".join(lines)


def _run_cli(argv: Sequence[str] | None, env: Mapping[str, str], runner: Runner) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    seats: list[Seat] = args.seat or [("seat", Path.cwd())]
    if len(seats) > MAX_SEATS or len({label for label, _ in seats}) != len(seats):
        parser.error(f"seat labels must be unique, at most {MAX_SEATS} seats")
    try:
        report = build_report(seats, env, args.timeout, runner, args.scratch, args.require_signed)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _run_cli(argv, os.environ, _run)


_DST_ENV = {
    "PATH": "/usr/bin", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsync", "GIT_CONFIG_VALUE_0": "none",
    "GIT_DIR": "/seat/.git", "GIT_INDEX_FILE": "/seat/.git/index", "GPG_TTY": "/dev/pts/0", "DISPLAY": ":0",
}
_DST_SIGNER_OK = (
    "#!/bin/sh\ncat >/dev/null\necho '[GNUPG:] SIG_CREATED D 1 8 00 1700000000 FAKE' >&2\n"
    "printf '%s\\n' '-----BEGIN PGP SIGNATURE-----' '' 'ZmFrZQ==' '-----END PGP SIGNATURE-----'\n"
)
_DST_SIGNER_FAIL = "#!/bin/sh\ncat >/dev/null\necho \"gpg: skipped \\\"$3\\\": No secret key\" >&2\nexit 2\n"


def _dst_world(rng: random.Random | None = None, **overrides: Any) -> dict[str, Any]:
    world: dict[str, Any] = {"config": None, "gpgsign": b"true", "format": "openpgp", "signer": "ok", "identity": True,
                             "init": None, "retry": None, "catfile": False, "mutate": False, "reads": 0}
    if rng is not None:
        calm = (None,) * 7
        inits = tuple((fault, kind) for fault in ("exit", "timeout") for kind in ("signed", "unsigned"))
        world.update(
            config=rng.choice((*calm, "timeout", "oserror", "exit", "garbled")),
            gpgsign=rng.choice((b"true", b"true", b"false", None)), format=rng.choice(FORMATS),
            signer=rng.choice(("ok", "ok", "ok", "hang", "odd", *range(len(SIGNING_MARKERS)))),
            identity=rng.random() < 0.85, init=rng.choice((*calm, *inits)),
            retry=rng.choice((*calm, "timeout", "exit")), catfile=rng.random() < 0.08, mutate=rng.random() < 0.08,
        )
    assert overrides.keys() <= world.keys()
    return world | overrides


class _FakeGit:
    def __init__(self, rng: random.Random, seats: Sequence[Seat], seed: int, scratch: Path) -> None:
        self.scratch, self.secret, self.calls = scratch, f"KEYSECRET{seed:04d}".encode(), 0
        self.worlds = {path: _dst_world(rng) for _, path in seats}
        self.world: dict[str, Any] = {}
        self.signed_failed = False

    def _config(self, world: dict[str, Any]) -> tuple[int, bytes, bytes]:
        world["reads"] += 1
        if world["config"] in ("timeout", "oserror"):
            raise subprocess.TimeoutExpired("git", 1.0) if world["config"] == "timeout" else FileNotFoundError("git")
        rows = [b"global\0user.email\nowner@" + self.secret, b"local\0user.signingkey\n" + self.secret,
                b"local\0core.bare\nfalse", b"local\0gpg.format\n" + world["format"].encode(),
                b"command\0core.hookspath\n/dev/null"]
        rows += [b"local\0commit.gpgsign\n" + world["gpgsign"]] if world["gpgsign"] else []
        rows += [b"local\0core.bare\ntrue"] if world["mutate"] and world["reads"] % 2 == 0 else []
        body = b"".join(row + b"\0" for row in rows)
        if world["config"] == "exit":
            return 128, b"", b"fatal: bad config line 1 in file .git/config\n"
        return 0, body[: len(body) - (world["config"] == "garbled")], b""

    def _commit(self, world: Mapping[str, Any], unsigned: bool) -> tuple[int, bytes, bytes]:
        assert self.signed_failed or not unsigned
        if unsigned and world["retry"] == "timeout":
            raise subprocess.TimeoutExpired("git", 1.0)
        if unsigned and world["retry"] == "exit":
            return 1, b"", b"fatal: unable to write for " + self.secret + b"\n"
        self.signed_failed = not unsigned
        if not world["identity"]:
            return 128, b"", b"fatal: no email was given and auto-detection is disabled\n"
        if unsigned or world["gpgsign"] != b"true" or world["signer"] == "ok":
            self.signed_failed = False
            return 0, b"", b""
        if world["signer"] == "hang":
            raise subprocess.TimeoutExpired("git", 1.0)
        marker = b"weird" if world["signer"] == "odd" else SIGNING_MARKERS[world["signer"]][0]
        return 128, b"", b"error: " + marker + b" for " + self.secret + b"\n"

    def _cat_file(self, world: Mapping[str, Any]) -> tuple[int, bytes, bytes]:
        if world["catfile"]:
            return 128, b"", b"fatal: bad object HEAD\n"
        signature = b"gpgsig -----BEGIN SIGNATURE-----\n " + self.secret + b"\n" if world["gpgsign"] == b"true" else b""
        return 0, b"tree 4b825dc\nauthor a\n" + signature + b"\ngpgsig in the message\n", b""

    def __call__(self, args: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        self.calls += 1
        verb = tuple(args[len(GIT):])
        assert self.calls <= 8 * MAX_SEATS and tuple(args[: len(GIT)]) == GIT and 0 < timeout <= MAX_TIMEOUT
        assert env["LC_ALL"] == "C" and env["GIT_TERMINAL_PROMPT"] == "0"
        if verb == CONFIG_READ:
            assert env["GIT_DIR"] == _DST_ENV["GIT_DIR"]
            self.world, self.signed_failed = self.worlds[cwd], False
            return subprocess.CompletedProcess(list(args), *self._config(self.world))
        world, repo = self.world, Path(env["GIT_DIR"]).parent
        kind, carried = repo.name.rpartition("-")[2], 3 + (world["gpgsign"] is not None)
        assert repo.parent.parent == self.scratch and env["GIT_WORK_TREE"] == str(repo)
        assert not (REPO_ENV | INTERACTIVE_ENV) & (env.keys() - {"GIT_DIR", "GIT_WORK_TREE"})
        assert env["GIT_CONFIG_COUNT"] == str(carried + 1) and env[f"GIT_CONFIG_KEY_{carried}"] == "core.fsync"
        assert env["GIT_CONFIG_VALUE_1"] == self.secret.decode()
        if verb[0] == "init":
            assert verb[-1] == str(repo) and cwd == repo.parent and kind in ("signed", "unsigned")
            if world["init"] == ("timeout", kind):
                raise subprocess.TimeoutExpired(list(args), timeout)
            return subprocess.CompletedProcess(list(args), 128 * (world["init"] == ("exit", kind)), b"", b"")
        assert cwd == repo
        if verb[0] == "commit":
            assert ("--no-gpg-sign" in verb) == (kind == "unsigned")
            return subprocess.CompletedProcess(list(args), *self._commit(world, kind == "unsigned"))
        assert verb == ("cat-file", "commit", "HEAD")
        return subprocess.CompletedProcess(list(args), *self._cat_file(world))


def _dst_expected(world: Mapping[str, Any], exists: bool, require_signed: bool) -> tuple[str, str]:
    if not exists:
        return "missing_dir", "none"
    if world["config"] is not None:
        return {"timeout": "git_timeout", "oserror": "git_unavailable"}.get(world["config"], "config_unreadable"), "none"
    sign, changed = world["gpgsign"] == b"true", "config_changed" if world["mutate"] else None
    for kind in ("signed", "unsigned"):
        if world["init"] == ("timeout", kind):
            return "git_timeout", "none"
        if world["init"] == ("exit", kind):
            return changed or "disposable_repo_failed", "none"
        if kind == "signed" and world["identity"] and (not sign or world["signer"] == "ok"):
            unsigned = "unsigned_commit" if require_signed else "unsigned_ok"
            reason = "disposable_repo_failed" if world["catfile"] else "signed_ok" if sign else unsigned
            return changed or reason, "none"
    if world["retry"] is not None:
        reason, cause = {"timeout": ("git_timeout", "none"), "exit": ("commit_failure", "unknown")}[world["retry"]]
        return changed or reason, cause
    if not world["identity"]:
        return changed or "commit_failure", "identity_missing"
    marker = SIGNING_MARKERS[world["signer"]][0] if isinstance(world["signer"], int) else b""
    cause = {"hang": "signing_timeout", "odd": "unknown"}.get(world["signer"]) or _cause(marker, SIGNING_MARKERS)
    return changed or "signing_failure", cause


def _dst_check(report: Mapping[str, Any], fake: _FakeGit, require_signed: bool) -> set[str]:
    for row in report["seats"]:
        world = fake.worlds[Path(row["dir"])]
        expected = _dst_expected(world, Path(row["dir"]).is_dir(), require_signed)
        failed = row["signed_attempt"] in ("failed", "timeout")
        assert (row["reason"], row["cause"]) == expected and row["ok"] == (expected[0] in OK_REASONS), (row, world)
        assert failed or row["unsigned_retry"] == "skipped", row
        assert row["reason"] != "signing_failure" or (failed and row["unsigned_retry"] == "ok"), row
        assert row["config_unchanged"] in (None, row["reason"] != "config_changed"), row
    failed_seats = sum(not row["ok"] for row in report["seats"])
    assert report["failed_seats"] == failed_seats and report["ok"] == (failed_seats == 0)
    assert fake.secret.decode() not in canon(report) + format_text(report) and not any(fake.scratch.iterdir())
    return {fact for row in report["seats"] for fact in (row["reason"], row["cause"])}


def _dst_seeds(root: Path) -> None:
    seen: set[str] = set()
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        scratch = root / f"scratch{seed}"
        scratch.mkdir(parents=True)
        seats = [(f"s{index}", root / f"seed{seed}" / f"s{index}") for index in range(rng.randint(1, 5))]
        for _, path in seats:
            if rng.random() < 0.9:
                path.mkdir(parents=True)
        fake, require_signed = _FakeGit(rng, seats, seed, scratch), rng.random() < 0.4
        seen |= _dst_check(build_report(seats, _DST_ENV, 1.0, fake, scratch, require_signed), fake, require_signed)
    wanted = REASONS | {"signing_timeout", "identity_missing", "no_secret_key", "pinentry_unavailable", "unknown"}
    assert wanted <= seen, wanted - seen


def _dst_pure() -> None:
    for table in (SIGNING_MARKERS, COMMIT_MARKERS):
        assert all(_cause(b"error: " + marker + b"\n", table) == cause for marker, cause in table)
    raw = b"global\0user.email\nA@b\0local\0commit.gpgsign\0local\0core.bare\nfalse\0command\0gpg.format\nssh\0"
    entries = _parse_config(raw)
    assert entries is not None and _parse_config(b"") == [] and None is _parse_config(raw[:-1]) is _parse_config(b"local\0")
    assert _settings(entries) == {"signing_requested": True, "format": "ssh", "carried_keys": ["commit.gpgsign", "user.email"]}
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false",
           "GIT_INDEX_FILE": "/seat/index", "DISPLAY": ":0", "HOME": "/home/seat"}
    probe = _probe_env(env, entries)
    assert probe is not None and _probe_env(env | {"GIT_CONFIG_COUNT": "many"}, entries) is None
    pairs = [(probe[f"GIT_CONFIG_KEY_{index}"], probe[f"GIT_CONFIG_VALUE_{index}"]) for index in range(3)]
    assert pairs == [("user.email", "A@b"), ("commit.gpgsign", "true"), ("commit.gpgsign", "false")]
    assert probe["GIT_CONFIG_COUNT"] == "3" and probe["HOME"] == "/home/seat" and not {"GIT_INDEX_FILE", "DISPLAY"} & probe.keys()


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = action()
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_tree(root: Path) -> dict[str, bytes | None]:
    return {str(item): item.read_bytes() if item.is_file() else None for item in sorted(root.rglob("*"))[:1024]}


def _dst_real_seats(root: Path, env: Mapping[str, str]) -> dict[str, Path]:
    root.mkdir(parents=True)
    signer, failing = root / "signer-ok", root / "signer-fail"
    for path, script in ((signer, _DST_SIGNER_OK), (failing, _DST_SIGNER_FAIL)):
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
    user = "[user]\n\tname = Seat Secret\n\tsigningkey = KEYSECRET1234\n"
    signing = "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = "
    configs = {
        "alpha": f"{signing}{signer}\n{user}", "beta": f"{signing}{failing}\n{user}", "gamma": user,
        "delta": f"{signing}{signer}\n[user]\n\tuseConfigOnly = true\n",
        "epsilon": f"[commit]\n\tgpgsign\n[gpg]\n\tprogram = {root / 'absent-gpg'}\n{user}",
    }
    for label, config in configs.items():
        assert _run((*GIT, "init", "-q", "--template=", label), root, env, DEFAULT_TIMEOUT).returncode == 0
        with (root / label / ".git" / "config").open("a", encoding="utf-8") as handle:
            handle.write(config)
    return {label: root / label for label in configs}


def _dst_real(root: Path) -> None:
    home, scratch, global_config = root / "home", root / "scratch", root / "gitconfig"
    home.mkdir(parents=True)
    scratch.mkdir()
    global_config.write_text("[user]\n\temail = global.secret@example.test\n", encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "GPG_TTY": "/dev/null",
           "GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1"}
    seats = _dst_real_seats(root / "seats", env)
    before = _dst_tree(root)
    target = root.with_name("real-out") / "report.json"
    argv = ("--json", "--strict", "--scratch", str(scratch), "--out", str(target),
            *(f"--seat={label}={path}" for label, path in seats.items()), f"--seat=absent={root / 'absent'}")
    code, output, errors = _capture(lambda: _run_cli(argv, env, _run))
    text = target.read_text(encoding="utf-8")
    report = json.loads(text)
    assert code == 1 and not output and not errors and text == canon(report) + "\n"
    rows = {row["seat"]: row for row in report["seats"]}
    facts = ("reason", "cause", "signed_attempt", "unsigned_retry", "signing_requested", "config_unchanged")
    assert {label: tuple(row[fact] for fact in facts) for label, row in rows.items()} == {
        "alpha": ("signed_ok", "none", "ok", "skipped", True, True),
        "beta": ("signing_failure", "no_secret_key", "failed", "ok", True, True),
        "gamma": ("unsigned_ok", "none", "ok", "skipped", False, True),
        "delta": ("commit_failure", "identity_missing", "failed", "failed", True, True),
        "epsilon": ("signing_failure", "program_missing", "failed", "ok", True, True),
        "absent": ("missing_dir", "none", "skipped", "skipped", None, None),
    }, rows
    assert rows["beta"]["carried_keys"] == ["commit.gpgsign", "gpg.program", "user.email", "user.name", "user.signingkey"]
    assert (report["signing_failures"], report["failed_seats"], report["seat_count"]) == (2, 4, 6)
    assert not any(secret in text for secret in ("Secret", "KEYSECRET", "example.test"))
    forced = {**env, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}
    row = build_report([("beta", seats["beta"])], forced, scratch=scratch, require_signed=True)["seats"][0]
    assert (row["reason"], row["signed_attempt"], row["signing_requested"]) == ("unsigned_commit", "ok", False), row
    with suppress(subprocess.TimeoutExpired):
        _run(("sh", "-c", "sleep 30 & wait"), scratch, env, 0.05)
        raise AssertionError("a hung signer must time out")
    assert _dst_tree(root) == before


def _dst_cli(root: Path) -> None:
    seat, scratch = root / "seat", root / "scratch"
    seat.mkdir(parents=True)
    scratch.mkdir()
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--seat", "--scratch", "--require-signed"))
    bad = (("--seat", "noequals"), ("--seat", "=dir"), ("--seat", "-x=dir"), ("--timeout", "0"), ("--timeout", "nan"),
           ("--seat", f"a={seat}", "--seat", f"a={seat}"), ("--seat", f"a={seat}", "--scratch", str(root / "absent")))
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and not output and "error:" in errors, argv
    fake = _FakeGit(random.Random(7), [("a", seat)], 7, scratch)
    fake.worlds[seat] = _dst_world(signer=[cause for _, cause in SIGNING_MARKERS].index("no_secret_key"))
    base = ("--seat", f"a={seat}", "--scratch", str(scratch))
    for strict, expected in ((False, 0), (True, 1)):
        argv = (*base, "--json", *(("--strict",) if strict else ()))
        code, output, errors = _capture(lambda argv=argv: _run_cli(argv, _DST_ENV, fake))
        report = json.loads(output)
        assert code == expected and not errors and output == canon(report) + "\n"
        assert (report["seats"][0]["reason"], report["seats"][0]["cause"]) == ("signing_failure", "no_secret_key")
    fake.worlds[seat] = _dst_world(gpgsign=b"false")
    target = root / "nested" / "report.json"
    argv = (*base, "--json", "--strict", "--require-signed", "--out", str(target))
    code, output, errors = _capture(lambda: _run_cli(argv, _DST_ENV, fake))
    assert code == 1 and not output and not errors
    assert json.loads(target.read_text(encoding="utf-8"))["seats"][0]["reason"] == "unsigned_commit"
    code, output, errors = _capture(lambda: _run_cli((*base, "--strict"), _DST_ENV, fake))
    assert code == 0 and not errors and output.startswith("Seat commit signing: PASS (1 seats, 0 failed")
    assert "a: unsigned_ok (cause=none, signing requested=no" in output and fake.secret.decode() not in output
    code, output, errors = _capture(lambda: _run_cli((*base, "--out", str(target / "blocked.json")), _DST_ENV, fake))
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_pure()
    with tempfile.TemporaryDirectory(prefix="seat-commit-signing-dst-", dir=root) as raw:
        _dst_seeds(Path(raw) / "fake")
        _dst_real(Path(raw) / "real")
        _dst_cli(Path(raw) / "cli")


if __name__ == "__main__":
    raise SystemExit(main())
