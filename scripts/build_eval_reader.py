#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("repo_suites", "tidegauge")
LEGAL = ("LICENSE", "NOTICE")
ROOTS = ("repo_suites/cli.py", "repo_suites/handoff_audit.py", "repo_suites/_handoff_demo.py",
         "repo_suites/batch_status.py", "repo_suites/partner_report.py",
         "repo_suites/message_report.py", "repo_suites/review_report.py", "repo_suites/trace_report.py", "repo_suites/regrade_diff.py", "tidegauge/cli.py")
MEMBER = re.compile(r"(?:repo_suites|tidegauge)(?:/[a-z0-9_]+)+\.py")
REV = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,127}")
SECRET = re.compile(rb"sk-(?:or-v1|ant-api\d\d)-[\w-]{20}|AKIA[0-9A-Z]{16}|gh[opsu]_[A-Za-z0-9]{36}|-----BEGIN [A-Z ]*PRIVATE KEY")
MAX_MEMBERS, MAX_MEMBER, MAX_TOTAL, MAX_LISTING = 1024, 4 << 20, 64 << 20, 8192
STAMP, MANIFEST, SHEBANG = (1980, 1, 1, 0, 0, 0), "eval_reader.json", b"#!/usr/bin/env python3\n"
BOOT = r'''import contextlib, hashlib, importlib, io, json, os, re, shlex, sys, tempfile, zipfile
from pathlib import Path

MEMBER = re.compile(r"(?:repo_suites|tidegauge)(?:/[a-z0-9_]+)+\.py")
LEGAL = ("LICENSE", "NOTICE")
SHARED = ("partner-report", "batch-status", "handoff-audit", "message-report", "review-report", "trace-report", "regrade-diff")
GAUGE = ("audit", "attrition", "overlap", "credit", "repairs", "stale", "context", "cooperbench", "delm", "pluribus", "handoff-debt", "lineage", "score", "compare", "rank")
PROGRAM = "python3 -I " + shlex.quote(sys.argv[0])
USAGE = """usage: %s COMMAND [ARGS]   (Python 3.12+ and git, offline)

  handoff-audit --demo | RUN [RUN ...]   trace task_done hashes through a shipped demo or saved runs
  batch-status FILE [--json]             count recorded and pending batch positions
  partner-report FILE [FILE ...]         compare saved teammate swaps and common references
  review-report RECEIPTS.jsonl           summarize a complete review batch
  message-report IMPACT.jsonl           compare the grades after removing message records
  message-report FILE --control-split   separate edit effects by saved grade, replay grade and verifier history
  message-report --delay-candidates RUN  list eligible receipt delays without regrading
  trace-report TRACES.jsonl              summarize saved review traces and grade reversals
  regrade-diff BEFORE AFTER              compare two files of regrade receipts
  tidegauge audit --demo                 compare a synthetic team with a cancelled reviewer to a clean control
  tidegauge credit --demo | FILE        match explicit credit to recorded tool effects in one run at a time
  tidegauge attrition --demo | PLAN LOG  check which planned conditions reached grading
  tidegauge overlap N A B              bound gains and regressions from paired pass totals
  tidegauge repairs --demo | FILE      check the base, individual and combined repairs
  tidegauge stale FILE                 compare consumer results before and after a helper change
  tidegauge cooperbench --demo         compare two passing runs with different tested patches
  tidegauge cooperbench RUN [OTHER]     inspect merge methods, trees, handoffs and test counts
  tidegauge pluribus DATASET            recount PluribusBench votes and test omissions
  tidegauge delm RUN [RUN ...]          check peer file writes in DeLM contexts
  tidegauge handoff-debt RUNS.jsonl      compare views on the same takeover attempts
  tidegauge lineage --demo | JOB         separate root work from copied and delegated ATIF v2 steps
  tidegauge context JOB --json           inspect prompt, cache and cost coverage across seats
  tidegauge audit|score|compare|rank     read Harbor job directories
  --license                              print the bundled license and any notices
  --version                              print the source commit and archive sha256

Add --help after a command for its options. No grader or recorded agent code runs.
The reader runs Git as your user. Only open trusted archives.
""" % PROGRAM
GAUGE_USAGE = """usage: %s tidegauge COMMAND [ARGS]

  audit --demo             audit 2 synthetic jobs with equal rewards (--strict exits 1)
  credit --demo | FILE     check which actor performed a claimed operation
  attrition --demo | PLAN LOG  compare missing trials with the plan
  overlap N A B            bound changed verdicts and check a regression limit
  repairs --demo | FILE    verify four repair snapshots
  stale FILE               compare STALE consumer results
  cooperbench --demo       compare two public records offline
  cooperbench RUN [OTHER]  compare patches and recorded tests with --checks
  pluribus DATASET          recount votes for each negotiation round
  delm RUN [RUN ...]        distinguish peer file writes from empty applies
  handoff-debt RUNS.jsonl   compare takeover views with repository only
  lineage --demo | JOB     inspect team activity and shared message references in ATIF v2
  audit JOB [JOB ...]      check saved Harbor trials
  context JOB [JOB ...]    check usage and separate each trajectory before measuring prompt growth
  score JOB [JOB ...]      estimate scores and error bars
  compare BEFORE AFTER     compare two arms by task
  rank JOB [JOB ...]       rank arms and report uncertainty

Add --help after a command for its options.
""" % PROGRAM

def fail(message):
    print("eval-reader: " + message, file=sys.stderr)
    return 2

def unpack(archive, target):
    with zipfile.ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("eval_reader.json"))
        members, listed = manifest["members"], bundle.namelist()
        names = sorted(set(listed) - {"__main__.py", "eval_reader.json"})
        if manifest["schema"] != "eval-reader.v1" or len(names) + 2 != len(listed) or names != sorted(members):
            raise ValueError("member list")
        if "LICENSE" not in names:
            raise ValueError("missing license")
        legal = {}
        for name in names:
            data = bundle.read(name)
            if hashlib.sha256(data).hexdigest() != members[name]:
                raise ValueError(name)
            if name in LEGAL:
                legal[name] = data
                continue
            if not MEMBER.fullmatch(name):
                raise ValueError(name)
            if target is None:
                continue
            path = target.joinpath(*name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    return manifest, legal

def run(module, args, gauge):
    options = args[:args.index("--")] if "--" in args else args
    help_requested = any(flag in options for flag in ("-h", "--help"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out if help_requested else sys.stdout), contextlib.redirect_stderr(err):
        try:
            code = module.main(args)
        except SystemExit as exc:
            code = exc.code
    original = "tidegauge " if gauge else "python -m repo_suites "
    command = PROGRAM + (" tidegauge " if gauge else " ")
    text = out.getvalue().replace("review-trace --json", "saved trace").replace("review-impact --runs", "review")
    text = text.replace("review-trace", "review trace").replace("review-impact", "review impact")
    sys.stdout.write(text.replace("regrade --json", "saved score").replace("usage: " + original, "usage: " + command))
    error = err.getvalue()
    if error.startswith("usage: " + original):
        error = error.replace("usage: " + original, "usage: " + command).replace("\n" + original, "\n" + command)
    sys.stderr.write(error)
    return code

def main(argv):
    if sys.version_info < (3, 12):
        return fail("Python 3.12 or newer is required")
    if not argv or (len(argv) == 1 and argv[0] in ("-h", "--help", "help")):
        (sys.stdout if argv else sys.stderr).write(USAGE)
        return 0 if argv else 2
    if argv[0] == "help" and (len(argv) == 2 and argv[1] in (*SHARED, "tidegauge")
                              or len(argv) == 3 and argv[1] == "tidegauge" and argv[2] in GAUGE):
        argv = [*argv[1:], "--help"]
    if len(argv) == 2 and argv[0] == "tidegauge" and argv[1] in ("--help", "-h"):
        sys.stdout.write(GAUGE_USAGE)
        return 0
    gauge = argv[0] == "tidegauge" and len(argv) > 1 and argv[1] in GAUGE
    meta = len(argv) == 1 and argv[0] in ("--version", "--license")
    if argv[0] not in SHARED and not gauge and not meta:
        return fail("unsupported command: " + " ".join(argv[:2]) + ". Run --help for the offline commands.")
    archive = os.path.dirname(os.path.abspath(__file__))
    sys.dont_write_bytecode = True
    if not meta:
        tempfile.tempdir = os.path.realpath(tempfile.gettempdir())
    with (contextlib.nullcontext() if meta else tempfile.TemporaryDirectory(prefix="eval-reader-")) as root:
        try:
            manifest, legal = unpack(archive, None if meta else Path(root))
            if argv[0] == "--version":
                with open(archive, "rb") as handle:
                    digest = hashlib.file_digest(handle, "sha256").hexdigest()
        except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as exc:
            return fail("archive integrity check failed (" + type(exc).__name__ + ")")
        if argv[0] == "--license":
            sys.stdout.buffer.write(b"\n".join(legal[name] for name in LEGAL if name in legal))
            return 0
        if argv[0] == "--version":
            print("eval-reader " + manifest["source_commit"] + " sha256 " + digest)
            return 0
        sys.path[:] = [root, *(p for p in sys.path if p and os.path.abspath(p) not in (archive, os.getcwd()))]
        module = importlib.import_module(("tidegauge" if gauge else "repo_suites") + ".cli")
        if not Path(module.__file__).resolve().is_relative_to(Path(root).resolve()):
            return fail("refusing a package loaded from outside the archive")
        return run(module, argv[1:] if gauge else argv, gauge)

raise SystemExit(main(sys.argv[1:]))
'''


def _fail(message: str) -> NoReturn:
    raise SystemExit(f"build_eval_reader: {message}")


def _git(*args: str, data: bytes = b"") -> bytes:
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": os.devnull, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}
    try:
        proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(ROOT), *args], input=data,
                              capture_output=True, env=env, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _fail(f"git {args[0]} did not run ({type(exc).__name__})")
    if proc.returncode != 0:
        _fail(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()[-300:]}")
    return proc.stdout


def _blobs(oids: list[str]) -> dict[str, bytes]:
    raw, at = _git("cat-file", "--batch", data="".join(f"{oid}\n" for oid in oids).encode()), 0
    found: dict[str, bytes] = {}
    for oid in oids:
        end = raw.index(b"\n", at)
        head = raw[at:end].decode("ascii").split(" ")
        size = int(head[2]) if len(head) == 3 else -1
        data = raw[end + 1:end + 1 + size]
        algorithm = "sha1" if len(oid) == 40 else "sha256"
        if head[:2] != [oid, "blob"] or hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest() != oid:
            _fail(f"unexpected Git object {oid}")
        found[oid], at = data, end + 2 + size
    assert at == len(raw) and len(found) == len(oids)
    return found


def _tree(commit: str) -> dict[str, bytes]:
    items = _git("ls-tree", "-r", "-z", "--full-tree", commit, "--", *PACKAGES, *LEGAL).split(b"\0")[:-1]
    if not 0 < len(items) <= MAX_LISTING:
        _fail("unexpected number of committed package files")
    paths: dict[str, str] = {}
    for item in items:
        meta, _, raw = item.partition(b"\t")
        mode, kind, oid = meta.decode("ascii").split(" ")
        name = raw.decode("utf-8")
        if name.endswith(".py") or name in LEGAL:
            if kind != "blob" or mode not in ("100644", "100755"):
                _fail(f"not a regular committed file: {name}")
            paths[name] = oid
    if "LICENSE" not in paths:
        _fail("the pinned revision has no root LICENSE")
    blobs = _blobs(sorted(set(paths.values())))
    return {name: blobs[oid] for name, oid in paths.items()}


def _literal(source: bytes, name: str) -> tuple[str, ...]:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == [name]:
            value = ast.literal_eval(node.value)
            if isinstance(value, tuple) and value and all(isinstance(v, str) for v in value):
                return value
    _fail(f"repo_suites/builder.py has no tuple {name}")


def _imports(path: str, files: dict[str, bytes]) -> list[str]:
    package, found = path.split("/")[:-1], list[tuple[str, bool]]()
    for node in ast.walk(ast.parse(files[path], filename=path)):
        if isinstance(node, ast.Import):
            found += [(alias.name, True) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level <= len(package), path
            base = package[:len(package) - node.level + 1] if node.level else []
            stem = ".".join([*base, *filter(None, [node.module])])
            found += [(stem, True), *((f"{stem}.{alias.name}", False) for alias in node.names)]
    paths = []
    for name, required in found:
        package_name = name.split(".")[0]
        if package_name not in PACKAGES and package_name not in sys.stdlib_module_names:
            _fail(f"{path} imports {name}, which is outside the reader packages")
        stem = name.replace(".", "/")
        hit = next((p for p in (stem + ".py", stem + "/__init__.py") if p in files), None)
        if hit is None and required and name.split(".")[0] in PACKAGES:
            _fail(f"{path}: cannot resolve {name} in the pinned tree")
        paths += [hit] if hit else []
    return paths


def _closure(files: dict[str, bytes]) -> list[str]:
    builder = files["repo_suites/builder.py"]
    pending = [*ROOTS, *(f"repo_suites/{n}.py" for n in _literal(builder, "SUITE_MODULES")),
               *(f"repo_suites/{n}" for n in _literal(builder, "VERIFIER_MODULES"))]
    chosen: set[str] = set()
    for _ in range(MAX_MEMBERS * 64):
        if not pending:
            return sorted(chosen)
        path = pending.pop()
        if path in chosen:
            continue
        if path not in files or len(chosen) >= MAX_MEMBERS:
            _fail(f"missing committed module or member limit reached at {path}")
        chosen.add(path)
        parts = path.split("/")
        pending += ["/".join([*parts[:i], "__init__.py"]) for i in range(1, len(parts))] + _imports(path, files)
    _fail("import closure did not settle")


def _check(name: str, data: bytes) -> None:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        _fail(f"{name} is not UTF-8")
    if not (name in LEGAL or MEMBER.fullmatch(name)) or len(data) > MAX_MEMBER or b"\0" in data or SECRET.search(data):
        _fail(f"refusing member {name}: unexpected path, size, binary data or credential pattern")


def _archive(files: dict[str, bytes], manifest: bytes) -> bytes:
    buffer = io.BytesIO()
    buffer.write(SHEBANG)
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as bundle:
        for name, data in (("__main__.py", BOOT.encode()), (MANIFEST, manifest), *sorted(files.items())):
            info = zipfile.ZipInfo(name, STAMP)
            info.create_system, info.external_attr = 3, 0o100644 << 16
            bundle.writestr(info, data)
    return buffer.getvalue()


def _target(raw: Path) -> Path:
    try:
        parent = raw.absolute().parent.resolve(strict=True)
    except OSError:
        _fail(f"missing output directory for {raw}")
    out = parent / raw.name
    if raw.suffix != ".pyz" or not parent.is_dir() or os.path.lexists(out) or parent.is_relative_to(ROOT):
        _fail("--out must be a new .pyz path in an existing directory outside the repository")
    return out


def _publish(out: Path, data: bytes) -> None:
    handle, temp = tempfile.mkstemp(prefix=".eval-reader-", dir=out.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o755)
        os.link(temp, out)
    except FileExistsError:
        _fail(f"refusing to overwrite {out}")
    finally:
        os.unlink(temp)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a reproducible offline Eval Lab reader from committed sources.")
    parser.add_argument("--out", type=Path, required=True, help="new .pyz path outside the repository")
    parser.add_argument("--rev", default="HEAD", help="Git revision to pin (default: HEAD)")
    args = parser.parse_args()
    if not REV.fullmatch(args.rev):
        parser.error("invalid --rev")
    out = _target(args.out)
    commit = _git("rev-parse", "--verify", "--end-of-options", f"{args.rev}^{{commit}}").decode().strip()
    tree = _git("rev-parse", "--verify", f"{commit}^{{tree}}").decode().strip()
    assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit), commit
    files = _tree(commit)
    chosen = {name: files[name] for name in _closure(files)}
    chosen.update({name: files[name] for name in LEGAL if name in files})
    for name, data in chosen.items():
        _check(name, data)
    if len(chosen) > MAX_MEMBERS or sum(map(len, chosen.values())) > MAX_TOTAL:
        _fail("archive members exceed the size limit")
    manifest = {"schema": "eval-reader.v1", "source_commit": commit, "source_tree": tree,
                "builder_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "requires": ["python>=3.12", "git"],
                "members": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(chosen.items())}}
    data = _archive(chosen, (json.dumps(manifest, sort_keys=True, indent=1) + "\n").encode())
    _publish(out, data)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    assert digest == hashlib.sha256(data).hexdigest()
    print(json.dumps({"out": str(out), "sha256": digest, "bytes": len(data), "source_commit": commit,
                      "source_tree": tree, "members": len(chosen),
                      "try": f"python3 -I {shlex.quote(str(out))} handoff-audit --demo"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
