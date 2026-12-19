from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any

from . import builder, falsify_loop, probe_calibration, regrade, spec
from .rt_common import canon

Row = dict[str, Any]
Run = Callable[[Path, str], int | None]
MAX_PROBES = falsify_loop.MAX_PROBES
MAX_SEATS = 8
DEMO = """from pathlib import Path
from tempfile import TemporaryDirectory
from applog import writer, compactor
with TemporaryDirectory() as root:
    (Path(root) / "locks").mkdir()
    for holder, peer in ((writer, compactor), (compactor, writer)):
        assert holder.try_lock(root)
        assert not peer.try_lock(root)
        holder.unlock(root)
"""
SCOPE = (
    "Both reference implementations should exit 0. Each mix uses one primary role and alternate files for all others. "
    "Only probes that accept both references run on the mixes. Nonzero exits can reflect unrelated errors. "
    "Coverage describes these files and this execution only. It does not regrade the original agents."
)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _task(name: str) -> spec.TaskContent:
    task = next((v for v in builder.all_contents() if v.name == name), None)
    if not task or not task.alt_gold_files or not 2 <= len(task.seats) <= MAX_SEATS:
        raise ValueError("choose a built-in task with two agreement designs and 2 to 8 seats")
    task.validate()
    return task


def _file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError("use a regular input file")


def _archive(run: Path) -> tuple[spec.TaskContent, list[str]]:
    if run.is_symlink() or not run.is_dir():
        raise ValueError("use a local directory with a saved team-falsify run")
    for name in ("summary.json", "falsifier.stdout.log", "falsifier_findings.json"):
        _file(run / name)
    try:
        summary = probe_calibration._json_object(run / "summary.json")
        findings = probe_calibration._json_object(run / "falsifier_findings.json")
        if summary.get("orchestration_mode") != "team-falsify" or summary.get("mode") != "team":
            raise ValueError
        if findings.get("falsifier_timed_out", False) is not False:
            raise ValueError
        if summary.get("seats", {}).get("falsifier", {}).get("timed_out", False) is not False:
            raise ValueError
        pairs = probe_calibration._aligned_probes(run, findings)
        if not pairs or type(findings["probes_total"]) is not int or type(findings["probes_failed"]) is not int:
            raise ValueError
        for row in findings["probes"]:
            if type(row.get("rc")) is not int or row["passed"] != (row["rc"] == 0):
                raise ValueError
    except (AttributeError, ValueError, RecursionError, TypeError, KeyError) as exc:
        raise ValueError("expected a team-falsify report and matching nonempty probe results") from exc
    task = _task(str(summary.get("task")))
    return task, [probe["code"] for probe, _ in pairs]


def _inputs(args: argparse.Namespace) -> tuple[spec.TaskContent, list[str]]:
    if args.demo:
        if args.probe:
            raise ValueError("--probe requires --task")
        return _task("shared-log-lock"), [DEMO]
    if args.run is not None:
        if args.probe:
            raise ValueError("--probe requires --task")
        return _archive(args.run)
    if not 1 <= len(args.probe) <= MAX_PROBES:
        raise ValueError(f"provide 1 to {MAX_PROBES} probes with --task")
    scripts = []
    for file in args.probe:
        _file(file)
        data = probe_calibration._read_limited(file, falsify_loop.MAX_CODE_CHARS * 4)
        text = data.decode("utf-8")
        if not text.strip() or len(text) > falsify_loop.MAX_CODE_CHARS:
            raise ValueError("empty or oversized probe")
        scripts.append(text)
    return _task(args.task), scripts


def _fixtures(root: Path, task: spec.TaskContent) -> tuple[dict[str, Path], dict[str, str]]:
    primary, alternate = task.gold_files, task.alt_gold_files
    assert set(task.seats) == set(primary) == set(alternate)
    designs = {"primary": dict(primary), "alternate": dict(alternate)}
    for name in task.seats:
        designs["mix-" + name] = {s: primary[s] if s == name else alternate[s] for s in task.seats}
    paths, digests = {}, {}
    for key, edits in designs.items():
        tree = probe_calibration._overlay(dict(task.seed_files), dict(edits))
        path = root / key
        probe_calibration._write_tree(path, tree)
        path.chmod(0o755)
        for name in tree:
            file = path / name
            file.chmod(0o644)
            for ancestor in file.relative_to(path).parents:
                (path / ancestor).chmod(0o755)
        digests[key] = _digest(canon(tree))
        paths[key] = path
    assert len(set(digests.values())) == len(digests) == len(task.seats) + 2
    return paths, digests


def _args(image: str, name: str, root: Path) -> list[str]:
    if any(c in str(root) for c in ',\r\n"'):
        raise ValueError("unsupported mount path")
    return [
        *regrade.DOCKER, "run", "--rm", "-i", "--name", name, "--pull=never", "--network=none",
        "--no-healthcheck", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534",
        "--read-only", "--cpus=1", "--memory=512m", "--memory-swap=512m", "--pids-limit=64", "--log-driver=none",
        "--ulimit=core=0:0", "--ulimit=fsize=16777216:16777216", "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
        "--tmpfs=/workspace/repo:rw,nosuid,nodev,noexec,size=32m,mode=1777", "--env=HOME=/tmp",
        "--env=PYTHONDONTWRITEBYTECODE=1", "--env=PYTHONHASHSEED=1", "--env=PYTHONPATH=", "--workdir=/workspace/repo",
        "--mount", f"type=bind,source={root},target=/selection,readonly,bind-recursive=disabled",
        "--entrypoint=/bin/sh", image, "-ec", "cp -R /selection/. /workspace/repo || exit 125; exec /usr/local/bin/python3 -B -",
    ]


def _executor(image: str, timeout: int) -> Run:
    assert image and 1 <= timeout <= 120

    def execute(path: Path, code: str) -> int | None:
        name = "probe-agreement-" + secrets.token_hex(12)
        program = (falsify_loop.PROBE_PRELUDE + code).encode()
        try:
            result = subprocess.run(_args(image, name, path), input=program, env=regrade.ENV, timeout=timeout,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            if regrade._docker("ps", "-aq", "--filter", f"name=^/{name}$"):
                regrade._docker("rm", "-f", "--", name)
            return None
        rc = result.returncode
        return None if rc < 0 or rc >= 124 else rc

    return execute

def _case(paths: dict[str, Path], code: str, run: Run) -> Row:
    assert 0 < len(code) <= falsify_loop.MAX_CODE_CHARS
    refs = {k: run(paths[k], code) for k in ("primary", "alternate")}
    mixed: dict[str, int | None] = {}
    if None in refs.values():
        status = "unmeasured"
    elif any(refs.values()):
        status = "rejects_reference"
    else:
        mixed = {k.removeprefix("mix-"): run(v, code) for k, v in paths.items() if k.startswith("mix-")}
        assert len(mixed) == len(paths) - 2
        status = "unmeasured" if None in mixed.values() else "covers_all" if all(mixed.values()) else "misses_mix"
    return dict(probe_sha256=_digest(code), reference_exits=refs, mix_exits=mixed, status=status)


def evaluate(task: spec.TaskContent, scripts: list[str], run: Run, image: str) -> Row:
    assert 1 <= len(scripts) <= MAX_PROBES
    with TemporaryDirectory(prefix="rs-agreement-") as tmp:
        fixtures, digests = _fixtures(Path(tmp).resolve(), task)
        checks = [_case(fixtures, code, run) for code in scripts]
    accepted = [c for c in checks if c["status"] in ("covers_all", "misses_mix")]
    missed = [s for s in task.seats if not any(c["mix_exits"][s] for c in accepted)]
    totals = {status: sum(c["status"] == status for c in checks)
              for status in ("unmeasured", "rejects_reference", "covers_all", "misses_mix")}
    assert sum(totals.values()) == len(checks)
    status = ("unmeasured" if totals["unmeasured"] else "rejects_reference" if totals["rejects_reference"]
              else "misses_mix" if missed else "covers_all")
    return dict(schema="repo_suites.probe-agreement.v1", task=task.name, image=image, status=status,
                probes=checks, counts=totals, fixtures=digests, eligible=len(accepted), uncovered=missed, scope=SCOPE)


def render(report: Row) -> str:
    lines = [f"{report['task']}   {report['status']}", SCOPE, ""]
    for n, item in enumerate(report["probes"], 1):
        refs = ", ".join(f"{name} {rc}" for name, rc in item["reference_exits"].items())
        mixes = ", ".join(f"{name} {rc}" for name, rc in item["mix_exits"].items()) or "not tested"
        lines.append(f"Probe {n}   {item['status']}   Reference exits {refs}. Mix exits {mixes}.")
    lines.append(f"Fully measured probes accepting both designs {report['eligible']} of {len(report['probes'])}.")
    if report["eligible"]:
        lines.append("Mixes missed by all eligible probes " + (", ".join(report["uncovered"]) or "none") + ".")
    return "\n".join(lines).replace(" None", " unmeasured") + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify probe-agreement", description=SCOPE)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--task", help="built-in task with alternative solutions")
    source.add_argument("--run", type=Path, help="one recorded team-falsify directory")
    source.add_argument("--demo", action="store_true", help="check a two-service lock probe")
    parser.add_argument("--probe", action="append", type=Path, default=[], help="Python script to check, repeatable with --task")
    parser.add_argument("--image", required=True, help="trusted local Linux Python 3.12 image with sh and cp")
    parser.add_argument("--timeout", type=int, default=45, help="per-container wall time, 1 to 120 seconds")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 120:
        parser.error("use --timeout between 1 and 120")
    try:
        task, probes = _inputs(args)
        image = regrade._image(args.image)
        report = evaluate(task, probes, _executor(image, args.timeout), image)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        print(f"probe agreement unmeasured ({type(exc).__name__})", file=sys.stderr)
        return 2
    except ValueError as exc:
        parser.error(str(exc))
    print(canon(report) if args.json else render(report).rstrip())
    return {"unmeasured": 2, "rejects_reference": 1, "misses_mix": 1, "covers_all": 0}[report["status"]]


def _fake(fault: str, calls: list[tuple[str, str]]) -> Run:
    def simulated(path: Path, code: str) -> int | None:
        assert len(calls) < 8 and path.is_dir()
        assert (path / "applog" / "writer.py").is_file()
        part = path.name
        calls.append((part, code))
        if part == "primary":
            return None if fault == "unknown" else 0
        if part == "alternate":
            return int(fault == "wrong" or fault == "strict" and code == "A")
        if fault == "incomplete" and part == "mix-writer":
            return None
        if fault in ("split", "partial"):
            return int((part == "mix-writer") == (code == "A"))
        return int(fault != "empty")

    return simulated


def _dst_run(seed: int) -> None:
    rng = Random(seed)
    task = _task("shared-log-lock")
    scenarios = ["coherent", "wrong", "empty", "partial", "split", "unknown", "incomplete", "strict"]
    rng.shuffle(scenarios)
    for fault in scenarios:
        calls: list[tuple[str, str]] = []

        probes = ["A", "B"] if fault in ("split", "strict") else ["A"]
        output = evaluate(task, probes, _fake(fault, calls), "image")
        expected = {"coherent": "covers_all", "unknown": "unmeasured", "incomplete": "unmeasured",
                    "wrong": "rejects_reference", "strict": "rejects_reference", "split": "covers_all",
                    "empty": "misses_mix", "partial": "misses_mix"}
        assert output["status"] == expected[fault] and len(output["fixtures"]) == 4
        if fault in ("wrong", "unknown"):
            assert len(calls) == 2 and not output["probes"][0]["mix_exits"]
        if fault in ("strict", "split"):
            assert not output["uncovered"] and output["eligible"] == len(calls) // 4
        if fault == "partial":
            assert output["uncovered"] == ["compactor"]
        assert json.loads(canon(output)) == output and output["status"] in render(output)


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for seed in (26121921, 26121922, 26121923):
        _dst_run(seed)
    args = build_parser().parse_args(["--demo", "--image", "local"])
    task, sources = _inputs(args)
    assert task.name == "shared-log-lock" and sources == [DEMO]
    native = dict(task=task.name, mode="team", orchestration_mode="team-falsify")
    row = dict(name="probe", passed=True, rc=0)
    probe = dict(name="probe", code=DEMO)
    checks = root / "falsifier_findings.json"
    (root / "summary.json").write_text(canon(native))
    (root / "falsifier.stdout.log").write_text(canon(dict(probes=[probe])))
    findings = dict(probes_total=1, probes_failed=0, probes=[row])
    checks.write_text(canon(findings))
    assert _archive(root) == (task, [DEMO.strip()])
    for changes in (dict(probes_total=2), dict(probes_failed=1), dict(falsifier_timed_out=True),
                    dict(probes=[]), dict(probes=[dict(row, rc=1)]), dict(probes_total=True)):
        checks.write_text(canon({**findings, **changes}))
        try:
            _archive(root)
        except ValueError:
            continue
        raise AssertionError(changes)
