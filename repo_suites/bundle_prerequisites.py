from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, BinaryIO

from .artifact_diff import BUNDLE_PATHS
from .rt_common import GIT, SEED_EMAIL, SEED_NAME, canon, git_env, run_git

MAX_HEADER_BYTES = 4 << 20
MAX_HEADER_LINE = 64 << 10
MAX_HEADER_LINES = 100_000
MAX_PACK_BYTES = 1 << 30
MAX_PACK_OBJECTS = 1_000_000
CHUNK = 64 << 10


def _header(stream: BinaryIO) -> tuple[str, dict[str, str], list[str]]:
    signature = stream.readline(MAX_HEADER_LINE + 1)
    if signature not in (b"# v2 git bundle\n", b"# v3 git bundle\n"):
        raise ValueError
    object_format = "sha1"
    capabilities: set[bytes] = set()
    heads: dict[str, str] = {}
    prerequisites: set[str] = set()
    records_started = False
    for _ in range(MAX_HEADER_LINES):
        line = stream.readline(MAX_HEADER_LINE + 1)
        if stream.tell() > MAX_HEADER_BYTES or len(line) > MAX_HEADER_LINE:
            raise OverflowError("bundle header exceeds the inspection size limit")
        if not line.endswith(b"\n") or b"\0" in line:
            raise ValueError
        if line == b"\n":
            if not heads:
                raise ValueError
            return object_format, heads, sorted(prerequisites)
        if line.startswith(b"@"):
            if signature != b"# v3 git bundle\n" or records_started:
                raise ValueError
            key, sep, value = line[1:-1].partition(b"=")
            if not sep or not value or key in capabilities:
                raise ValueError
            if key == b"object-format" and value in (b"sha1", b"sha256"):
                object_format = value.decode("ascii")
            elif key != b"filter":
                raise ValueError
            capabilities.add(key)
            continue
        records_started = True
        prerequisite = line.startswith(b"-")
        record = line[1:-1] if prerequisite else line[:-1]
        raw_oid, sep, raw_name = record.partition(b" ")
        width = 40 if object_format == "sha1" else 64
        if len(raw_oid) != width or re.fullmatch(rb"[0-9a-fA-F]+", raw_oid) is None:
            raise ValueError
        oid = raw_oid.decode("ascii").lower()
        if prerequisite:
            if heads:
                raise ValueError
            prerequisites.add(oid)
        else:
            if not sep or not raw_name or any(byte <= 32 or byte == 127 for byte in raw_name):
                raise ValueError
            name = os.fsdecode(raw_name)
            if name in heads:
                raise ValueError
            heads[name] = oid
    raise OverflowError("bundle header exceeds the inspection line limit")


def _validate_pack(stream: BinaryIO, offset: int, object_format: str) -> None:
    digest = hashlib.new(object_format)
    end = stream.seek(0, 2) - digest.digest_size
    remaining = end - offset
    if remaining < 12:
        raise ValueError
    if remaining > MAX_PACK_BYTES:
        raise OverflowError("bundle pack exceeds the inspection size limit")
    stream.seek(offset)
    header = stream.read(12)
    signature, version, count = struct.unpack(">4sII", header)
    if signature != b"PACK" or version not in (2, 3):
        raise ValueError
    if count > MAX_PACK_OBJECTS:
        raise OverflowError("bundle pack exceeds the inspection object limit")
    remaining -= len(header)
    digest.update(header)
    for _ in range((remaining + CHUNK - 1) // CHUNK):
        chunk = stream.read(min(CHUNK, remaining))
        if not chunk:
            raise ValueError
        digest.update(chunk)
        remaining -= len(chunk)
    if remaining or stream.read(digest.digest_size) != digest.digest():
        raise ValueError


def _restore_env() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    return env


def _quiet_git(args: list[str], repo: Path, *, data: bytes | None = None) -> bool:
    return subprocess.run(
        [*GIT, *args], cwd=repo, env=_restore_env(),
        stdin=None if data is not None else subprocess.DEVNULL,
        input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=120, check=False,
    ).returncode == 0


def _restore_heads(repo: Path, heads: dict[str, str]) -> bool:
    if any(name != "HEAD" and not name.startswith("refs/") for name in heads):
        return False
    records = b"".join(
        b"update " + os.fsencode(name) + b"\0" + oid.encode("ascii") + b"\0\0"
        for name, oid in heads.items() if name != "HEAD"
    )
    if records and not _quiet_git(["update-ref", "--stdin", "-z"], repo, data=records):
        return False
    if "HEAD" in heads and not _quiet_git(["update-ref", "--no-deref", "HEAD", heads["HEAD"]], repo):
        return False
    result = run_git(["show-ref", "--head"], cwd=repo, env=_restore_env(), check=False)
    if result.returncode != 0:
        return False
    actual = dict(line.split(b" ", 1)[::-1] for line in result.stdout.splitlines())
    if any(actual.get(os.fsencode(name)) != oid.encode("ascii") for name, oid in heads.items()):
        return False
    return _quiet_git(["fsck", "--connectivity-only", "--no-reflogs", "--no-dangling"], repo)


def _index_pack(repo: Path, stream: BinaryIO, offset: int, missing: list[str]) -> str:
    size = os.fstat(stream.fileno()).st_size - offset
    os.lseek(stream.fileno(), offset, os.SEEK_SET)
    with tempfile.TemporaryFile() as errors:
        result = subprocess.run(
            [*GIT, "index-pack", "--stdin", "--threads=1", "--fsck-objects"],
            cwd=repo, env=_restore_env(), stdin=stream, stdout=subprocess.DEVNULL, stderr=errors,
            timeout=120, check=False,
        )
        if result.returncode != 0:
            errors.seek(max(0, errors.tell() - 256))
            if missing and re.search(rb"(?:^|\n)fatal: pack has [1-9][0-9]* unresolved deltas?\n$", errors.read(256)):
                return "missing_prerequisites"
            return "corrupt_pack"
    pack = next((repo / "objects" / "pack").glob("*.pack"), None)
    if pack is None or pack.stat().st_size != size:
        return "corrupt_pack"
    return "missing_prerequisites" if missing else "indexed"


def _restore(bundle: Path, stream: BinaryIO, offset: int, object_format: str, heads: dict[str, str], missing: list[str]) -> str:
    with tempfile.TemporaryDirectory(prefix="rs-bundle-") as directory:
        repo = Path(directory)
        if not _quiet_git(["init", "--bare", "--template=", f"--object-format={object_format}"], repo):
            raise RuntimeError("cannot initialize isolated bundle repository")
        if not _quiet_git(["bundle", "list-heads", str(bundle)], repo):
            return "invalid_header"
        status = _index_pack(repo, stream, offset, missing)
        if status != "indexed":
            return status
        return "restorable" if _restore_heads(repo, heads) else "unrestorable_heads"


def inspect_bundle(bundle: Path) -> dict[str, Any]:
    heads: dict[str, str] = {}
    missing: list[str] = []
    status = "invalid_header"
    with bundle.open("rb") as stream:
        try:
            object_format, heads, missing = _header(stream)
        except ValueError:
            return {"status": status, "heads": heads, "missing_prerequisites": missing, "ok": False}
        offset = stream.tell()
        status = "corrupt_pack"
        try:
            _validate_pack(stream, offset, object_format)
        except (ValueError, struct.error):
            pass
        else:
            status = _restore(bundle.resolve(), stream, offset, object_format, heads, missing)
    return {"status": status, "heads": heads, "missing_prerequisites": missing, "ok": status == "restorable"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.bundle_prerequisites",
        description="Check whether the bundle alone can restore every advertised head into an empty repository.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", type=Path, help="inspect the saved Git bundle in this run directory")
    source.add_argument("--bundle", type=Path, help="inspect this Git bundle directly")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the bundle cannot restore all heads")
    parser.add_argument("--out", type=Path, help="write the report outside the input run instead of stdout")
    return parser


def _input_bundle(run: Path | None, bundle: Path | None) -> Path:
    assert (run is None) != (bundle is None)
    if bundle is not None:
        if bundle.is_symlink():
            raise ValueError(f"not a regular bundle file: {bundle}")
        return bundle.resolve()
    assert run is not None
    if run.is_symlink() or not run.is_dir():
        raise ValueError(f"not a run directory: {run}")
    root = run.resolve()
    for name in BUNDLE_PATHS:
        candidate = root / name
        if candidate.resolve() != candidate:
            raise ValueError(f"bundle path contains a symlink: {candidate}")
        if candidate.exists():
            return candidate
    return root / BUNDLE_PATHS[0]


def _format_text(report: dict[str, Any]) -> str:
    heads = report["heads"]
    missing = report["missing_prerequisites"]
    lines = [f"{report['bundle']}: {report['status']}", f"Advertised heads: {len(heads)}"]
    lines.extend(f"  {ref} {oid}" for ref, oid in heads.items())
    lines.append(f"Missing prerequisite commits: {len(missing)}")
    lines.extend(f"  {oid}" for oid in missing)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        bundle = _input_bundle(args.run, args.bundle)
        if not bundle.exists():
            report = {"ok": False, "status": "missing_bundle", "heads": {}, "missing_prerequisites": []}
        elif not bundle.is_file():
            raise ValueError(f"not a regular bundle file: {bundle}")
        else:
            report = inspect_bundle(bundle)
        report["bundle"] = str(bundle)
        text = canon(report) if args.json else _format_text(report)
        text = text.encode("utf-8", "backslashreplace").decode("utf-8") if not text.isascii() else text
        if args.out is None:
            print(text)
        else:
            output = args.out.resolve()
            if output == bundle or (output.exists() and bundle.exists() and output.samefile(bundle)):
                raise ValueError("output must not overwrite the input bundle")
            if args.run is not None and output.is_relative_to(args.run.resolve()):
                raise ValueError("output must be outside the input run")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(text + "\n", encoding="utf-8")
    except (OSError, OverflowError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_fixture(root: Path, fmt: str) -> dict[str, Any]:
    root.mkdir()
    repo = root / "src"
    run_git(["init", "--template=", "-q", "-b", "main", f"--object-format={fmt}", str(repo)])

    def git(*args: str) -> str:
        return run_git(args, cwd=repo).stdout.decode().strip()

    lines = [f"line {i}\n" for i in range(400)]
    (repo / "big.txt").write_text("".join(lines))
    (repo / "a.txt").write_text("a\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    git("tag", "v1")
    git("checkout", "-qb", "topic")
    (repo / "t.txt").write_text("t\n")
    git("add", "-A")
    git("commit", "-qm", "topic")
    git("tag", "-a", "v2", "-m", "release")
    git("checkout", "-q", "main")
    heads = {"HEAD": git("rev-parse", "HEAD")}
    for row in git("for-each-ref", "--format=%(refname) %(objectname)").splitlines():
        ref, oid = row.split()
        heads[ref] = oid
    assert len(heads) == 5 and heads["HEAD"] == heads["refs/heads/main"] == heads["refs/tags/v1"]
    assert heads["refs/tags/v2"] != heads["refs/heads/topic"]
    git("bundle", "create", str(root / "full.bundle"), "--all")
    lines[200] = "changed\n"
    (repo / "big.txt").write_text("".join(lines))
    git("commit", "-aqm", "tip")
    base, tip = heads["HEAD"], git("rev-parse", "main")
    git("bundle", "create", str(root / "inc.bundle"), "main", f"^{base}")
    assert len(base) == len(tip) == (64 if fmt == "sha256" else 40) and base != tip
    return {"heads": heads, "base": base, "tip": tip, "full": root / "full.bundle", "inc": root / "inc.bundle"}


def _dst_split(path: Path) -> tuple[bytes, bytes]:
    data = path.read_bytes()
    cut = data.index(b"\n\n") + 2
    return data[:cut], data[cut:]


def _dst_cases(work: Path, sha1: dict[str, Any], sha256: dict[str, Any]) -> list[tuple[Path, str, dict[str, str], list[str]]]:
    head, pack = _dst_split(sha1["full"])
    inc = sha1["inc"].read_bytes()
    full = sha1["full"].read_bytes()
    tip_heads = {"refs/heads/main": sha1["tip"]}
    topic = sha1["heads"]["refs/heads/topic"]
    made: list[tuple[Path, str, dict[str, str], list[str]]] = []

    def put(name: str, data: bytes, status: str, heads: dict[str, str], missing: list[str]) -> None:
        path = work / f"{name}.bundle"
        path.write_bytes(data)
        made.append((path, status, heads, missing))

    def flip(data: bytes) -> bytes:
        return data[:-1] + bytes([data[-1] ^ 0xFF])

    v3 = b"# v3 git bundle\n@object-format=sha1\n" + full[full.index(b"\n") + 1 :]
    phantom = b"# v2 git bundle\n" + f"{topic} refs/heads/topic\n{sha1['tip']} refs/heads/main\n\n".encode() + pack
    sorted_phantom = {"refs/heads/main": sha1["tip"], "refs/heads/topic": topic}
    put("full", full, "restorable", sha1["heads"], [])
    put("full-v3", v3, "restorable", sha1["heads"], [])
    put("full-sha256", sha256["full"].read_bytes(), "restorable", sha256["heads"], [])
    put("inc", inc, "missing_prerequisites", tip_heads, [sha1["base"]])
    put("inc-sha256", sha256["inc"].read_bytes(), "missing_prerequisites", {"refs/heads/main": sha256["tip"]}, [sha256["base"]])
    put("full-corrupt", flip(full), "corrupt_pack", sha1["heads"], [])
    put("inc-corrupt", flip(inc), "corrupt_pack", tip_heads, [sha1["base"]])
    bad_type = bytearray(pack[:-20])
    bad_type[12] &= 0x8F
    put("invalid-object", head + bad_type + hashlib.sha1(bad_type).digest(), "corrupt_pack", sha1["heads"], [])
    oid = sha1["base"]
    partial = run_git(["pack-objects", "--stdout"], cwd=sha1["full"].parent / "src", data=(oid + "\n").encode()).stdout
    put("missing-tree", f"# v2 git bundle\n{oid} refs/heads/main\n\n".encode() + partial, "unrestorable_heads", {"refs/heads/main": oid}, [])
    put("phantom-head", phantom, "unrestorable_heads", sorted_phantom, [])
    put("bad-oid", b"# v2 git bundle\nnothex refs/heads/main\n\n" + pack, "invalid_header", {}, [])
    put("garbage", b"garbage\n", "invalid_header", {}, [])
    put("empty", b"", "invalid_header", {}, [])
    put("truncated-header", head[:-1], "invalid_header", {}, [])
    assert head.startswith(b"# v2 git bundle\n") and len({path.name for path, *_ in made}) == len(made)
    return made


def _dst_main(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue()


def _dst_check_case(case: tuple[Path, str, dict[str, str], list[str]]) -> None:
    path, status, heads, missing = case
    before = path.read_bytes()
    report = inspect_bundle(path)
    assert report["status"] == status and report["ok"] is (status == "restorable"), path.name
    assert report["heads"] == heads and report["missing_prerequisites"] == missing, path.name
    assert path.read_bytes() == before


def _dst_check_cli(work: Path, sha1: dict[str, Any]) -> None:
    code, out = _dst_main("--help")
    assert code == 0 and "--bundle" in out and "--run" in out and "--strict" in out
    code, out = _dst_main("--bundle", str(sha1["inc"]))
    assert code == 0 and "missing_prerequisites" in out and sha1["base"] in out and not out.lstrip().startswith("{")
    code, out = _dst_main("--bundle", str(sha1["full"]), "--strict")
    assert code == 0 and "restorable" in out
    run = work / "run"
    run.mkdir()
    shutil.copyfile(sha1["inc"], run / "repo.bundle")
    direct = inspect_bundle(run / "repo.bundle")
    for strict, expect in ((False, 0), (True, 1)):
        code, out = _dst_main("--run", str(run), "--json", *(("--strict",) if strict else ()))
        shown = json.loads(out)
        assert out == canon(shown) + "\n"
        assert code == expect and {key: shown[key] for key in direct} == direct
    nested = work / "out" / "deep" / "report.json"
    assert run not in nested.parents
    code, out = _dst_main("--run", str(run), "--json", "--strict", "--out", str(nested))
    assert code == 1 and out == ""
    text = nested.read_text(encoding="utf-8")
    saved = json.loads(text)
    assert text == canon(saved) + "\n" and {key: saved[key] for key in direct} == direct
    text_out = work / "out" / "report.txt"
    code, out = _dst_main("--bundle", str(sha1["full"]), "--out", str(text_out))
    assert code == 0 and out == "" and "restorable" in text_out.read_text()


def _dst_check_protection(work: Path) -> None:
    run = work / "run"
    target = run / "repo.bundle"
    before = target.read_bytes()
    for argv in (["--run", str(run)], ["--bundle", str(target)]):
        code, out = _dst_main(*argv, "--json", "--out", str(target))
        assert code == 2 and out == "" and target.read_bytes() == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bundle-prereq-", dir=root) as scratch:
        work = Path(scratch)
        sha1 = _dst_fixture(work / "sha1", "sha1")
        sha256 = _dst_fixture(work / "sha256", "sha256")
        cases = _dst_cases(work, sha1, sha256)
        for case in cases:
            _dst_check_case(case)
        _dst_check_cli(work, sha1)
        _dst_check_protection(work)


if __name__ == "__main__":
    raise SystemExit(main())
