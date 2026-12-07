from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, run_git

SCHEMA = 1
DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 60.0
MAX_SEATS = 64
MAX_CONFIG_ENTRIES = 256
ROLES = ("author", "committer")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
IDENT = re.compile(rb"(.*) <([^<>\n]*)> ([0-9]+) ([+-][0-9]{4})\n?")
EMAIL = re.compile(rb"[^@\s<>]+@[^@\s<>]+")
CONFIG_PATTERN = r"^(user|author|committer)\.(name|email)$"
CONFIG_KEYS = frozenset(f"{scope}.{field}" for scope in ("user", *ROLES) for field in ("name", "email"))
FAILURE_MARKERS = (
    (b"auto-detection is disabled", "auto_detect_disabled"),
    (b"unable to auto-detect email", "email_undetectable"),
    (b"unable to auto-detect name", "name_undetectable"),
    (b"empty ident name", "empty_name"),
    (b"disallowed characters", "invalid_name"),
    (b"invalid date format", "invalid_date"),
)
REASONS = frozenset((
    "ok", "missing_dir", "config_unreadable", "git_timeout", "git_unavailable", "git_var_failed",
    "malformed_ident", "invalid_email", "implicit_identity", "shared_identity",
    *(reason for _, reason in FAILURE_MARKERS),
))
SOURCES = frozenset(("env", "role_config", "user_config", "email_env", "implicit", "unknown"))
DST_SEEDS = tuple(range(48))

Runner = Callable[[Sequence[str], Path, Mapping[str, str], float], subprocess.CompletedProcess[bytes]]
Identity = tuple[bytes, bytes]
Seat = tuple[str, Path]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number in (0, 60]") from exc
    if not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("timeout must be a number in (0, 60]")
    return value


def _seat(raw: str) -> Seat:
    label, sep, directory = raw.partition("=")
    if not sep or not directory or LABEL.fullmatch(label) is None:
        raise argparse.ArgumentTypeError("seat must be LABEL=DIR with LABEL matching [A-Za-z0-9][A-Za-z0-9._-]*")
    return label, Path(directory).absolute()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_git_identity",
        description="Check Git author and committer identity in each seat without committing "
        "or printing names and email addresses.",
    )
    parser.add_argument("--seat", action="append", type=_seat, default=[], metavar="LABEL=DIR",
                        help="seat label and Git work directory; repeatable, default seat=CWD")
    parser.add_argument("--require-explicit", action="store_true",
                        help="fail roles that fall back to an auto-detected name or email")
    parser.add_argument("--require-distinct", action="store_true",
                        help="fail roles whose identity matches another seat")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help="timeout per Git command in (0, 60], default 5")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any role fails")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _git(args: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return run_git(args, cwd=cwd, env=env, timeout=timeout, check=False)


def _git_env(env: Mapping[str, str]) -> dict[str, str]:
    return {**env, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}


def _read_config(
    cwd: Path, env: Mapping[str, str], timeout: float, runner: Runner
) -> dict[str, bytes] | None:
    proc = runner(("config", "-z", "--get-regexp", CONFIG_PATTERN), cwd, _git_env(env), timeout)
    if proc.returncode == 1 and not proc.stdout:
        return {}
    entries = proc.stdout.split(b"\0")
    if proc.returncode != 0 or len(entries) > MAX_CONFIG_ENTRIES + 1 or entries[-1]:
        return None
    values: dict[str, bytes] = {}
    for entry in entries[:-1]:
        key, _, value = entry.partition(b"\n")
        name = key.decode("ascii", "replace").lower()
        if name not in CONFIG_KEYS:
            return None
        values[name] = value
    return values


def _sources(role: str, config: Mapping[str, bytes], env: Mapping[str, str]) -> tuple[str, str]:
    assert role in ROLES
    sources: list[str] = []
    for field in ("name", "email"):
        if f"GIT_{role.upper()}_{field.upper()}" in env:
            sources.append("env")
        elif f"{role}.{field}" in config:
            sources.append("role_config")
        elif f"user.{field}" in config:
            sources.append("user_config")
        elif field == "email" and env.get("EMAIL"):
            sources.append("email_env")
        else:
            sources.append("implicit")
    return sources[0], sources[1]


def _role_row(reason: str, name_source: str = "unknown", email_source: str = "unknown") -> dict[str, Any]:
    assert reason in REASONS and name_source in SOURCES and email_source in SOURCES
    explicit = "implicit" not in (name_source, email_source) and "unknown" not in (name_source, email_source)
    return {"ok": reason == "ok", "reason": reason, "name_source": name_source,
            "email_source": email_source, "explicit": explicit}


def _failure_reason(stderr: bytes) -> str:
    for marker, reason in FAILURE_MARKERS:
        if marker in stderr:
            return reason
    return "git_var_failed"


def _classify(proc: subprocess.CompletedProcess[bytes], explicit: bool, require_explicit: bool) -> tuple[str, Identity | None]:
    if proc.returncode != 0:
        return _failure_reason(proc.stderr), None
    match = IDENT.fullmatch(proc.stdout)
    if match is None:
        return "malformed_ident", None
    identity = (match[1], match[2])
    if not match[1].strip():
        return "empty_name", identity
    if EMAIL.fullmatch(match[2]) is None:
        return "invalid_email", identity
    if require_explicit and not explicit:
        return "implicit_identity", identity
    return "ok", identity


def _probe_role(
    role: str, cwd: Path, env: Mapping[str, str], timeout: float, runner: Runner,
    config: Mapping[str, bytes], require_explicit: bool,
) -> tuple[dict[str, Any], Identity | None]:
    name_source, email_source = _sources(role, config, env)
    try:
        proc = runner(("var", f"GIT_{role.upper()}_IDENT"), cwd, _git_env(env), timeout)
    except subprocess.TimeoutExpired:
        return _role_row("git_timeout", name_source, email_source), None
    except OSError:
        return _role_row("git_unavailable", name_source, email_source), None
    explicit = "implicit" not in (name_source, email_source)
    reason, identity = _classify(proc, explicit, require_explicit)
    return _role_row(reason, name_source, email_source), identity if reason == "ok" else None


def _probe_seat(
    seat: Seat, env: Mapping[str, str], timeout: float, runner: Runner, require_explicit: bool
) -> tuple[dict[str, Any], dict[str, Identity | None]]:
    label, directory = seat
    row: dict[str, Any] = {"seat": label, "dir": str(directory)}
    none: dict[str, Identity | None] = {role: None for role in ROLES}
    reason = "missing_dir" if not directory.is_dir() else None
    config: dict[str, bytes] | None = None
    if reason is None:
        try:
            config = _read_config(directory, env, timeout, runner)
            reason = "config_unreadable" if config is None else None
        except subprocess.TimeoutExpired:
            reason = "git_timeout"
        except OSError:
            reason = "git_unavailable"
    if reason is not None or config is None:
        assert reason is not None
        return row | {role: _role_row(reason) for role in ROLES}, none
    identities = dict(none)
    for role in ROLES:
        row[role], identities[role] = _probe_role(role, directory, env, timeout, runner, config, require_explicit)
    return row, identities


def _mark_shared(
    rows: Sequence[dict[str, Any]], identities: Sequence[Mapping[str, Identity | None]], require_distinct: bool
) -> None:
    assert len(rows) == len(identities) <= MAX_SEATS
    for role in ROLES:
        owners: dict[Identity, list[str]] = {}
        for row, owned in zip(rows, identities, strict=True):
            identity = owned[role]
            if identity is not None:
                owners.setdefault(identity, []).append(row["seat"])
        for row, owned in zip(rows, identities, strict=True):
            identity = owned[role]
            others = [] if identity is None else sorted(set(owners[identity]) - {row["seat"]})
            row[f"shared_{role}_with"] = others
            if require_distinct and others:
                row[role] = _role_row("shared_identity", row[role]["name_source"], row[role]["email_source"])


def build_report(
    seats: Sequence[Seat], env: Mapping[str, str], timeout: float = DEFAULT_TIMEOUT,
    runner: Runner = _git, require_explicit: bool = False, require_distinct: bool = False,
) -> dict[str, Any]:
    assert 0 < len(seats) <= MAX_SEATS and 0 < timeout <= MAX_TIMEOUT
    assert len({label for label, _ in seats}) == len(seats)
    rows: list[dict[str, Any]] = []
    identities: list[dict[str, Identity | None]] = []
    for seat in seats:
        row, owned = _probe_seat(seat, env, timeout, runner, require_explicit)
        rows.append(row)
        identities.append(owned)
    _mark_shared(rows, identities, require_distinct)
    for row, owned in zip(rows, identities, strict=True):
        author, committer = owned["author"], owned["committer"]
        row["author_matches_committer"] = None if author is None or committer is None else author == committer
        row["ok"] = row["author"]["ok"] and row["committer"]["ok"]
    failed = sum(not row[role]["ok"] for row in rows for role in ROLES)
    return {"schema": SCHEMA, "ok": failed == 0, "seat_count": len(rows), "failed_roles": failed,
            "require_explicit": require_explicit, "require_distinct": require_distinct, "seats": rows}


def _role_text(role: str, row: Mapping[str, Any]) -> str:
    return f"{role} {row['reason']} (name={row['name_source']}, email={row['email_source']})"


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [f"Seat Git identity: {verdict} ({report['seat_count']} seats, {report['failed_roles']} failed roles)"]
    for row in report["seats"]:
        same = {None: "unknown", True: "yes", False: "no"}[row["author_matches_committer"]]
        shared = ",".join(sorted(set(row["shared_author_with"]) | set(row["shared_committer_with"]))) or "none"
        roles = "; ".join(_role_text(role, row[role]) for role in ROLES)
        lines.append(f"{row['seat']}: {roles}; author=committer {same}; shared with {shared}")
    return "\n".join(lines)


def _run_cli(argv: Sequence[str] | None, env: Mapping[str, str], runner: Runner) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    seats: list[Seat] = args.seat or [("seat", Path.cwd())]
    if len(seats) > MAX_SEATS:
        parser.error(f"at most {MAX_SEATS} seats")
    if len({label for label, _ in seats}) != len(seats):
        parser.error("seat labels must be unique")
    report = build_report(seats, env, args.timeout, runner, args.require_explicit, args.require_distinct)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    return _run_cli(argv, os.environ, _git)


class _FakeGit:
    def __init__(self, rng: random.Random, seats: Sequence[Seat], seed: int) -> None:
        names = (f"Ada Secret {seed}", f"Bo Hidden {seed}")
        emails = (f"ada.secret{seed}@example.test", f"bo{seed}@corp.test", f"bare-local{seed}")
        self.implicit = (f"Implicit Person {seed}".encode(), f"implicit{seed}@host.test".encode())
        self.implicit_ok = rng.random() < 0.6
        self.secrets = {*names, *emails} | {part.decode() for part in self.implicit}
        self.env: dict[str, str] = {"PATH": "/usr/bin"}
        for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL", "EMAIL"):
            if rng.random() < 0.2:
                self.env[key] = rng.choice((*emails, "") if "EMAIL" in key else (*names, ""))
        keys = sorted(CONFIG_KEYS)
        self.configs = {
            path: {key: rng.choice(emails if key.endswith("email") else names).encode()
                   for key in keys if rng.random() < 0.4}
            for _, path in seats
        }
        self.config_only = {path: rng.random() < 0.2 for _, path in seats}
        faults = ("timeout", "oserror", "exit3", "garbled", "leaky")
        self.faults = {(path, kind): rng.choice(faults) for _, path in seats
                       for kind in ("config", *ROLES) if rng.random() < 0.12}
        self.calls = 0

    def _value(self, cwd: Path, role: str, field: str) -> bytes | None:
        config = self.configs[cwd]
        env_key = f"GIT_{role.upper()}_{field.upper()}"
        if env_key in self.env:
            return self.env[env_key].encode()
        for key in (f"{role}.{field}", f"user.{field}"):
            if key in config:
                return config[key]
        if field == "email" and self.env.get("EMAIL"):
            return self.env["EMAIL"].encode()
        return None

    def ident(self, cwd: Path, role: str) -> tuple[int, bytes, bytes]:
        email, name = self._value(cwd, role, "email"), self._value(cwd, role, "name")
        if email is None and self.config_only[cwd]:
            return 128, b"", b"fatal: no email was given and auto-detection is disabled\n"
        if email is None and not self.implicit_ok:
            return 128, b"", b"fatal: unable to auto-detect email address (got 'x@" + self.implicit[1] + b"')\n"
        email = self.implicit[1] if email is None else email
        if name is None and self.config_only[cwd]:
            return 128, b"", b"fatal: no name was given and auto-detection is disabled\n"
        name = self.implicit[0] if name is None else name
        if not name:
            return 128, b"", b"fatal: empty ident name (for <" + email + b">) not allowed\n"
        return 0, name + b" <" + email + b"> 1700000000 +0000\n", b""

    def __call__(
        self, args: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        assert env["LC_ALL"] == "C" and 0 < timeout <= MAX_TIMEOUT and cwd in self.configs
        self.calls += 1
        assert self.calls <= 3 * MAX_SEATS
        kind = "config" if args[0] == "config" else args[1].split("_")[1].lower()
        fault = self.faults.get((cwd, kind))
        if fault == "timeout":
            raise subprocess.TimeoutExpired(list(args), timeout)
        if fault == "oserror":
            raise FileNotFoundError("git")
        if kind == "config":
            return self._config(args, cwd, fault)
        code, stdout, stderr = self.ident(cwd, kind)
        if fault == "garbled":
            return subprocess.CompletedProcess(args, 0, stdout[:7], b"")
        if fault in ("leaky", "exit3"):
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: odd failure for " + stdout)
        return subprocess.CompletedProcess(args, code, stdout, stderr)

    def _config(self, args: Sequence[str], cwd: Path, fault: str | None) -> subprocess.CompletedProcess[bytes]:
        config = self.configs[cwd]
        if fault in ("exit3", "garbled", "leaky"):
            return subprocess.CompletedProcess(args, 3, b"", b"fatal: bad config line 1 in file .git/config\n")
        if not config:
            return subprocess.CompletedProcess(args, 1, b"", b"")
        body = b"".join(key.upper().encode() + b"\n" + value + b"\0" for key, value in config.items())
        return subprocess.CompletedProcess(args, 0, body, b"")


def _dst_expected(world: _FakeGit, path: Path, role: str, require_explicit: bool) -> tuple[str, Identity | None]:
    if not path.is_dir():
        return "missing_dir", None
    config_fault = world.faults.get((path, "config"))
    if config_fault is not None:
        return {"timeout": "git_timeout", "oserror": "git_unavailable"}.get(config_fault, "config_unreadable"), None
    fault = world.faults.get((path, role))
    if fault is not None:
        mapped = {"timeout": "git_timeout", "oserror": "git_unavailable", "garbled": "malformed_ident"}
        return mapped.get(fault, "git_var_failed"), None
    explicit = "implicit" not in _sources(role, world.configs[path], world.env)
    return _classify(subprocess.CompletedProcess([], *world.ident(path, role)), explicit, require_explicit)


def _dst_check(report: Mapping[str, Any], world: _FakeGit, flags: tuple[bool, bool]) -> None:
    expected = {(row["seat"], role): _dst_expected(world, Path(row["dir"]), role, flags[0])
                for row in report["seats"] for role in ROLES}
    for row in report["seats"]:
        for role in ROLES:
            reason, identity = expected[(row["seat"], role)]
            shared = sorted(seat for (seat, other), value in expected.items()
                            if other == role and seat != row["seat"] and value[0] == "ok" and value[1] == identity)
            if identity is None or reason != "ok":
                shared = []
            assert row[f"shared_{role}_with"] == shared, (row, role, shared)
            reason = "shared_identity" if flags[1] and shared else reason
            assert row[role]["reason"] == reason and row[role]["ok"] == (reason == "ok"), (row, role, reason)
            if row[role]["name_source"] != "unknown":
                assert (row[role]["name_source"], row[role]["email_source"]) == _sources(
                    role, world.configs[Path(row["dir"])], world.env)
        assert row["ok"] == (row["author"]["ok"] and row["committer"]["ok"])
    failed = sum(not row[role]["ok"] for row in report["seats"] for role in ROLES)
    assert report["failed_roles"] == failed and report["ok"] == (failed == 0)
    rendered = canon(report) + format_text(report)
    assert not any(secret in rendered for secret in world.secrets), rendered


def _dst_seeds(root: Path) -> set[str]:
    seen: set[str] = set()
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        seats: list[Seat] = []
        for index in range(rng.randint(1, 5)):
            path = root / f"seed{seed}" / f"s{index}"
            if rng.random() < 0.9:
                path.mkdir(parents=True, exist_ok=True)
            seats.append((f"s{index}", path))
        world = _FakeGit(rng, seats, seed)
        flags = (rng.random() < 0.4, rng.random() < 0.4)
        report = build_report(seats, world.env, 1.0, world, *flags)
        _dst_check(report, world, flags)
        seen |= {row[role]["reason"] for row in report["seats"] for role in ROLES}
    assert {"ok", "missing_dir", "git_timeout", "malformed_ident", "invalid_email"} <= seen, seen
    return seen


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = action()
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_repo(path: Path, env: Mapping[str, str], settings: Mapping[str, str]) -> None:
    run_git(("init", "-q", str(path)), env=env, timeout=5.0)
    for key, value in settings.items():
        run_git(("config", key, value), cwd=path, env=env, timeout=5.0)


def _dst_real(root: Path) -> None:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root / "home"),
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_COMMITTER_NAME": "Real Committer", "GIT_COMMITTER_EMAIL": "real.committer@example.test"}
    alpha, beta, gamma = root / "alpha", root / "beta", root / "gamma"
    _dst_repo(alpha, env, {"author.name": "Real Author", "user.email": "real.author@example.test"})
    _dst_repo(beta, env, {"user.useConfigOnly": "true", "user.name": "Real Author"})
    _dst_repo(gamma, env, {"user.name": "Real Author", "author.email": "real.author@example.test"})
    seats = [("alpha", alpha), ("beta", beta), ("gamma", gamma)]
    target = root / "out" / "report.json"
    argv = ("--json", "--strict", "--require-distinct", "--out", str(target),
            *(f"--seat={label}={path}" for label, path in seats))
    code, output, errors = _capture(lambda: _run_cli(argv, env, _git))
    text = target.read_text(encoding="utf-8")
    report = json.loads(text)
    assert code == 1 and not output and not errors and text == canon(report) + "\n"
    rows = {row["seat"]: row for row in report["seats"]}
    assert rows["alpha"]["author"]["reason"] == rows["gamma"]["author"]["reason"] == "shared_identity"
    assert (rows["alpha"]["author"]["name_source"], rows["alpha"]["author"]["email_source"]) == ("role_config", "user_config")
    assert (rows["gamma"]["author"]["name_source"], rows["gamma"]["author"]["email_source"]) == ("user_config", "role_config")
    assert rows["beta"]["author"]["reason"] == "auto_detect_disabled"
    assert rows["beta"]["committer"]["reason"] == "shared_identity"
    assert rows["beta"]["committer"]["name_source"] == rows["beta"]["committer"]["email_source"] == "env"
    assert rows["alpha"]["shared_committer_with"] == ["beta", "gamma"]
    assert rows["alpha"]["author_matches_committer"] is False
    assert rows["alpha"]["committer"]["name_source"] == "env" and rows["alpha"]["committer"]["reason"] == "shared_identity"
    assert not any(secret in text for secret in ("Real ", "example.test"))
    for path in (alpha, beta, gamma):
        head = run_git(("rev-parse", "--verify", "-q", "HEAD"), cwd=path, env=env, timeout=5.0, check=False)
        objects = run_git(("count-objects", "-v"), cwd=path, env=env, timeout=5.0)
        assert head.returncode != 0 and b"count: 0\n" in objects.stdout and b"in-pack: 0\n" in objects.stdout
    code, output, errors = _capture(lambda: _run_cli(("--seat", f"alpha={alpha}"), env, _git))
    assert code == 0 and not errors and output.startswith("Seat Git identity: PASS (1 seats")
    assert "author ok (name=role_config, email=user_config)" in output and "Real " not in output


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--seat", "--require-explicit"))
    bad = (("--seat", "noequals"), ("--seat", "=dir"), ("--seat", "-x=dir"), ("--timeout", "0"),
           ("--timeout", "nan"), ("--seat", f"a={root}", "--seat", f"a={root}"))
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and not output and "error:" in errors, argv
    world = _FakeGit(random.Random(7), [("a", root)], 7)
    world.faults = {(root, "config"): "timeout"}
    for strict, expected in ((False, 0), (True, 1)):
        argv = ("--json", "--seat", f"a={root}", *(("--strict",) if strict else ()))
        code, output, errors = _capture(lambda argv=argv: _run_cli(argv, world.env, world))
        report = json.loads(output)
        assert code == expected and not errors and report["seats"][0]["author"]["reason"] == "git_timeout"
    blocked = root / "file"
    blocked.write_text("x", encoding="utf-8")
    argv = ("--seat", f"a={root}", "--out", str(blocked / "report.json"))
    code, output, errors = _capture(lambda: _run_cli(argv, world.env, world))
    assert code == 2 and not output and "error:" in errors
    assert build_parser().parse_args([]).timeout == DEFAULT_TIMEOUT


def _dst_classify() -> None:
    ok = subprocess.CompletedProcess([], 0, b"A B <a@b.c> 1 +0000\n", b"")
    assert _classify(ok, True, True) == ("ok", (b"A B", b"a@b.c"))
    assert _classify(ok, False, True)[0] == "implicit_identity"
    assert _classify(ok, False, False)[0] == "ok"
    for code, stdout, stderr, reason in (
        (0, b"A <a@b.c>\n", b"", "malformed_ident"),
        (0, b"A <a> 1 +0000\n", b"", "invalid_email"),
        (0, b"A <> 1 +0000\n", b"", "invalid_email"),
        (0, b" <a@b.c> 1 +0000\n", b"", "empty_name"),
        (128, b"", b"fatal: invalid date format: x\n", "invalid_date"),
        (128, b"", b"fatal: name consists only of disallowed characters: <>\n", "invalid_name"),
        (128, b"", b"fatal: unable to auto-detect name (got 'x')\n", "name_undetectable"),
        (1, b"", b"", "git_var_failed"),
    ):
        assert _classify(subprocess.CompletedProcess([], code, stdout, stderr), True, False)[0] == reason


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_classify()
    with tempfile.TemporaryDirectory(prefix="seat-git-identity-dst-", dir=root) as raw:
        scratch = Path(raw)
        seen = _dst_seeds(scratch / "fake")
        assert seen <= REASONS
        _dst_real(scratch / "real")
        (scratch / "cli").mkdir()
        _dst_cli(scratch / "cli")


if __name__ == "__main__":
    raise SystemExit(main())
