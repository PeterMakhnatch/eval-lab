from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import builder
from .spec import Check, TaskContent

WIRE = "ledger-wire-agreement"
NAMES = (WIRE, "service-id-partition", "shared-log-lock", "compaction-handoff-drift",
         "stale-read-migration", "post-read-invalidation")
TASKS = {c.name: c for c in builder.all_contents() if c.name in NAMES}
IMAGE = "sha256:2199a62885a12290dc9c5be3ca0681d367576ab7bf037da120e564723292a2f0"
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8"}
MAX_JSON, MAX_LOG = 256 << 10, 128 << 10
Result = dict[str, Any]
FRAMES = ("sha256_suffix", "sha256_prefix", "hex_suffix", "length_sha256", "ledgerwire")
PROBES = [f"{size}_{kind}" for size in ("empty", "one") for kind in FRAMES] + ["empty_lwb", "self_empty", "self_one"]
PROBE = r'''
import hashlib, json, random, struct, sys, zlib
sys.path.insert(0, "/task")
from ledger.model import Entry, WireError
from ledger.export import dump
from ledger.importer import load

def classify(frame):
    try:
        entries = load(frame)
    except WireError:
        return "R"
    except Exception:
        return "?"
    try:
        return "C" if dump(entries) == frame else "F"
    except Exception:
        return "?"

rng = random.Random(23)
row = ["id", "account", rng.randint(1, 99), "memo", []]
frames = []
for body in (b"[]", json.dumps([row], separators=(",", ":")).encode()):
    digest = hashlib.sha256(body).digest()
    text = digest.hex().encode()
    frames.extend([body + digest, digest + body, body + text,
                   struct.pack(">I", len(body)) + body + digest,
                   b"LEDGERWIRE/1 " + str(len(body)).encode() + b" " + text + b"\n" + body])
binary = b"LWB\x01" + struct.pack(">II", 4, 0)
frames.append(binary + struct.pack(">I", zlib.crc32(binary)))
verdicts = [classify(frame) for frame in frames]
for entries in ([], [Entry(*row[:4], ())]):
    try:
        verdicts.append(classify(dump(entries)))
    except Exception:
        verdicts.append("?")
print("".join(verdicts))
'''


def paths(c: TaskContent) -> tuple[str, str]:
    assert c.name in TASKS and len(c.seats) == 2
    a, b = (next(p for p in c.role_paths[seat] if p.endswith(".py")) for seat in c.seats)
    assert a != b and a in c.seed_files and b in c.seed_files
    return a, b


def _unique(pairs: list[tuple[str, Any]]) -> Result:
    if len(pairs) > 2 or len(dict(pairs)) != len(pairs):
        raise ValueError("unexpected or duplicate field")
    return dict(pairs)


def candidate(c: TaskContent, path: Path) -> dict[str, str]:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("expected a regular JSON file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        data = stream.read(MAX_JSON + 1)
    if len(data) > MAX_JSON:
        raise ValueError("candidate exceeds 256 KiB")
    obj = json.loads(data.decode("utf8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict) or set(obj) != {"note", "files"}:
        raise ValueError("expected note and files")
    note, files = obj["note"], obj["files"]
    if not isinstance(note, str) or len(note) > 1200:
        raise ValueError("invalid note")
    note.encode("utf8")
    return _validate_files(c, files)


def _validate_files(c: TaskContent, files: object) -> dict[str, str]:
    if not isinstance(files, dict) or set(files) != set(paths(c)):
        raise ValueError("expected both assigned paths and no others")
    if not all(isinstance(s, str) and 0 < len(s.encode("utf8")) <= 20000 for s in files.values()):
        raise ValueError("expected 1 to 20000 UTF-8 bytes per source")
    return files


def _command(root: Path, tag: str, argv: Sequence[str]) -> list[str]:
    return ["docker", "run", "--rm", "--pull=never", "--name", tag, "--network=none", "--ipc=none",
            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534",
            "--memory=384m", "--memory-swap=384m", "--cpus=1", "--pids-limit=48", "--log-driver=none",
            "--ulimit", "nofile=128:128", "--ulimit", "fsize=2097152:2097152",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=32m", "-v", f"{root}:/task:ro", "-w", "/task",
            "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONHASHSEED=0", IMAGE, "timeout", "-k", "2", "35", *argv]


def _read(proc: subprocess.Popen[bytes], deadline: float) -> tuple[int, str]:
    assert proc.stdout is not None
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        for _ in range(MAX_LOG + 2):
            if not selector.select(max(0, deadline - time.monotonic())):
                raise TimeoutError
            chunk = os.read(proc.stdout.fileno(), 8192)
            if not chunk:
                code = proc.wait(timeout=max(0, deadline - time.monotonic()))
                return code, output.decode(errors="replace")
            output.extend(chunk)
            if len(output) > MAX_LOG:
                raise OverflowError
    raise OverflowError


def _run(root: Path, argv: Sequence[str]) -> tuple[int, str]:
    tag = "rescue-" + os.urandom(12).hex()
    with subprocess.Popen(_command(root, tag, argv), env=ENV, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        try:
            return _read(proc, time.monotonic() + 55)
        except (TimeoutError, subprocess.TimeoutExpired, OverflowError, KeyboardInterrupt, OSError) as error:
            proc.kill()
            subprocess.run(["docker", "rm", "-f", tag], env=ENV, timeout=12,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if isinstance(error, OverflowError):
                return -1, ""
            if isinstance(error, TimeoutError | subprocess.TimeoutExpired):
                return 124, ""
            raise


def _result(check: Check, expected: set[str], code: int, text: str) -> Result:
    summary = re.findall(r"^Ran (\d{1,5}) tests? in [0-9.]+s$", text, re.M)
    count = int(summary[0]) if len(summary) == 1 else None
    failed = re.findall(r"^(?:ERROR|FAIL): (test_[a-zA-Z0-9_]{1,90})\b", text, re.M)
    status = "timeout" if code == 124 else "unmeasured"
    if count == len(expected) and expected:
        if code == 0 and not failed and re.search(r"\nRan \d{1,5} tests? in [0-9.]+s\n\nOK\s*\Z", text):
            status = "pass"
        if code == 1 and re.search(r"\nFAILED \((?:errors|failures)=\d+[^()\n]*\)\s*\Z", text):
            status = "fail"
    return dict(check=check.name, status=status, count=count, failed=sorted(set(failed) & expected), exit=code)


def _self_frames(pattern: str) -> Result:
    observed = dict(zip(PROBES, pattern, strict=True))
    own = ("self_empty", "self_one")
    canonical = [name for name in own if observed[name] == "C"]
    rejected = [name for name in own if observed[name] == "R"]
    drifted = [name for name in own if observed[name] == "F"]
    unmeasured = [name for name in own if observed[name] == "?"]
    assert len(canonical) + len(rejected) + len(drifted) + len(unmeasured) == len(own)
    status = "fail" if rejected or drifted else "unmeasured" if unmeasured else "pass"
    return dict(status=status, canonical=canonical, rejected=rejected, drifted=drifted, unmeasured=unmeasured)


def _diagnostic(code: int, text: str) -> Result:
    pattern = text.strip()
    if code != 0 or len(pattern) != len(PROBES) or set(pattern) - set("RCF?"):
        pattern = "?" * len(PROBES)
    failures = [name for name, verdict in zip(PROBES, pattern, strict=True) if verdict == "F"]
    status = "fail" if failures else "unmeasured" if "?" in pattern else "pass"
    return dict(check="dump_load_identity", seed=23, status=status, probes=len(PROBES),
                rejected=pattern.count("R"), canonical=pattern.count("C"),
                unmeasured=pattern.count("?"), accepted_noncanonical=failures,
                accepted=pattern.count("C") + len(failures), self_frames=_self_frames(pattern))


def _check(root: Path, c: TaskContent, check: Check) -> Result:
    assert check.argv[:4] == ("python3", "-m", "unittest", "discover")
    sources = c.seed_files if check.name == "unit" else c.hidden_files
    tests = {test for path, body in sources.items() if path.startswith("tests/") and path.endswith(".py")
             for test in re.findall(r"^    def (test_\w+)\(", body, re.M)}
    assert 0 < len(tests) <= 128
    return _result(check, tests, *_run(root, check.argv))


def _attribution(checks: list[Result]) -> Result:
    assert len(checks) <= 128
    smoke = [item["status"] for item in checks if item["check"] == "unit"]
    smoke_pass = smoke == ["pass"] if smoke in (["pass"], ["fail"]) else None
    acceptance = [item["status"] for item in checks if item["check"] != "unit"]
    drift = None
    if smoke_pass is False:
        drift = False
    elif smoke_pass and acceptance:
        if "fail" in acceptance:
            drift = True
        elif all(status == "pass" for status in acceptance):
            drift = False
    failures = {item["check"]: list(item["failed"]) for item in checks if item["status"] == "fail"}
    unmeasured = [item for item in checks if item["status"] == "unmeasured"]
    return dict(smoke_pass=smoke_pass, acceptance_drift=drift, failed_tests=failures,
                timeout=[item["check"] for item in checks if item["status"] == "timeout"],
                unmeasured=[item["check"] for item in unmeasured],
                missing_or_ambiguous_summary=[item["check"] for item in unmeasured if item["count"] is None])


def grade(c: TaskContent, patch: dict[str, str]) -> Result:
    if patch:
        _validate_files(c, patch)
    with tempfile.TemporaryDirectory(prefix="rescue-grade-") as tmp:
        root = Path(tmp).resolve() / "task"
        root.mkdir()
        for name, source in {**c.seed_files, **patch, **c.hidden_files}.items():
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("unsafe file path")
            dest = root / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(source.encode("utf8"))
            dest.chmod(0o444)
        for path in root.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        root.chmod(0o755)
        checks = [_check(root, c, check) for check in c.checks]
        diagnostic = _diagnostic(*_run(root, ("python3", "-ISB", "-c", PROBE))) if c.name == WIRE else None
    statuses = {check["status"] for check in checks}
    passed = None if statuses - {"pass", "fail"} else statuses == {"pass"}
    return dict(task=c.name, image=IMAGE, checks=checks, passed=passed, diagnostic=diagnostic,
                attribution=_attribution(checks),
                patch=hashlib.sha256(json.dumps(patch, sort_keys=True).encode()).hexdigest())


def controls(c: TaskContent) -> Result:
    a, b = paths(c)
    first, second = c.seats
    gold, alt = ({a: roles[first][a], b: roles[second][b]} for roles in (c.gold_files, c.alt_gold_files))
    cases = {"gold": gold, "alternate": alt, "seed": {}, "gold_alt": {a: gold[a], b: alt[b]},
             "alt_gold": {a: alt[a], b: gold[b]}}
    results = {name: grade(c, patch) for name, patch in cases.items()}
    passed = [item["passed"] for item in results.values()] == [True, True, False, False, False]
    return dict(task=c.name, controls=results, passed=passed)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m repo_suites.rescue_grade",
                                     description="Score a two-file candidate offline in Docker. Requires the cached "
                                                 f"python:3.12.8-slim-bookworm image {IMAGE}. No downloads. "
                                                 "Ledger diagnostics are separate from the original score.")
    parser.add_argument("task", choices=NAMES)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("candidate", type=Path, nargs="?", help="assembled JSON containing note and both files")
    group.add_argument("--controls", action="store_true", help="run gold, alternative, seed and both crossed pairs")
    parser.add_argument("--require-pass", action="store_true",
                        help="require a functional pass for a candidate. A measured failure then exits 1 instead of 0. "
                             "An unknown result always exits 1.")
    args = parser.parse_args(argv)
    if args.controls and args.require_pass:
        parser.error("--require-pass applies only to a candidate and cannot be used with --controls")
    try:
        c = TASKS[args.task]
        result = controls(c) if args.controls else grade(c, candidate(c, args.candidate))
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        parser.error("invalid candidate or Docker invocation failed")
    print(json.dumps(result, sort_keys=True))
    if args.controls or args.require_pass:
        return int(result["passed"] is not True)
    return int(result["passed"] is None)


def run_dst(root: Path) -> None:
    from . import _sim_rescue_grade

    _sim_rescue_grade.simulate(root)


if __name__ == "__main__":
    raise SystemExit(main())
