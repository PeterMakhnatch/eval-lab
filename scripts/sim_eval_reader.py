#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from repo_suites import _handoff_demo, regrade_diff, review_report  # noqa: E402
from repo_suites import cli as suites_cli  # noqa: E402
from repo_suites.rt_common import canon  # noqa: E402
from tidegauge import cli as gauge_cli  # noqa: E402
from tidegauge import sim_fixture  # noqa: E402

SEEDS = (2026121711, 2026121712, 2026121713)
BUILD = ROOT / "scripts" / "build_eval_reader.py"
REFUSED = ("run", "regrade", "regrade-at", "replay", "docker-smoke", "store", "verify health", "tidegauge live", "tidegauge")
RUN_FAULTS = ("missing_bundle", "truncated_events", "flipped_event_byte", "planted_task_json")
Main = Callable[[list[str]], int]


def _env(work: Path) -> dict[str, str]:
    closed = "http://127.0.0.1:9"
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(work / "home"), "TMPDIR": str(work / "tmp"),
            "LC_ALL": "C", "http_proxy": closed, "https_proxy": closed, "all_proxy": closed, "PIP_NO_INDEX": "1"}


def _proc(work: Path, argv: list[str], env: dict[str, str], clean: bool = True) -> tuple[int, str, str]:
    proc = subprocess.run(argv, cwd=work / "cwd", env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=600, check=False)
    assert not clean or "Traceback" not in proc.stderr, (argv[2:], proc.stderr[-2000:])
    assert not any((work / "cwd").iterdir()) and not any((work / "tmp").iterdir()), argv[2:]
    return proc.returncode, proc.stdout, proc.stderr


def _reader(app: Path, work: Path, args: Sequence[str], poison: Path | None = None, clean: bool = True) -> tuple[int, str, str]:
    env = _env(work) | ({"PYTHONPATH": str(poison)} if poison else {})
    return _proc(work, [sys.executable, *([] if poison else ["-I"]), str(app), *args], env, clean)


def _same(app: Path, work: Path, args: list[str], main: Main = suites_cli.main, poison: Path | None = None) -> int:
    code, out, _ = _reader(app, work, args, poison)
    stream = StringIO()
    with redirect_stdout(stream), redirect_stderr(StringIO()):
        expected = main(args[1:] if main is gauge_cli.main else args)
    assert (code, out) == (expected, stream.getvalue()), (args, code, expected)
    return code


def _build(work: Path) -> tuple[Path, dict]:
    reports = []
    for out in (work / "a" / "reader.pyz", work / "b" / "reader.pyz"):
        out.parent.mkdir()
        code, text, err = _proc(work, [sys.executable, "-I", str(BUILD), "--out", str(out)], _env(work))
        assert code == 0, err
        reports.append(json.loads(text))
    app = work / "a" / "reader.pyz"
    data = app.read_bytes()
    same = [{k: v for k, v in r.items() if k not in ("out", "try")} for r in reports]
    assert data == (work / "b" / "reader.pyz").read_bytes() and same[0] == same[1] and reports[0]["out"] == str(app)
    assert hashlib.sha256(data).hexdigest() == reports[0]["sha256"] and data.startswith(b"#!/usr/bin/env python3\n")
    for out in (app, ROOT / "scripts" / "eval-reader-sim.pyz", work / "a" / "reader.zip", work / "absent" / "r.pyz"):
        before = out.read_bytes() if out.exists() else None
        assert _proc(work, [sys.executable, "-I", str(BUILD), "--out", str(out)], _env(work))[0] != 0, out
        assert (out.read_bytes() if out.exists() else None) == before, out
    assert os.listdir(work / "a") == ["reader.pyz"]
    with zipfile.ZipFile(app) as bundle:
        infos, manifest = bundle.infolist(), json.loads(bundle.read("eval_reader.json"))
    names = [info.filename for info in infos]
    assert names[:2] == ["__main__.py", "eval_reader.json"] and names[2:] == sorted(manifest["members"])
    assert all((i.date_time, i.external_attr, i.compress_type) == ((1980, 1, 1, 0, 0, 0), 0o100644 << 16, 0) for i in infos)
    assert manifest["source_commit"] == reports[0]["source_commit"] and len(names) - 2 == reports[0]["members"]
    for needed in ("repo_suites/handoff_audit.py", "repo_suites/rt_verify_ext.py", "tidegauge/commands/audit.py"):
        assert needed in manifest["members"], needed
    return app, reports[0]


def _front(app: Path, work: Path, report: dict, rng: random.Random) -> None:
    code, out, _ = _reader(app, work, ["--help"])
    assert code == 0 and "Only open trusted archives" in out and "handoff-audit" in out
    assert _reader(app, work, [])[0] == 2 and _reader(app, work, ["handoff-audit", "--help"])[0] == 0
    code, out, _ = _reader(app, work, ["--version"])
    assert code == 0 and out.split() == ["eval-reader", report["source_commit"], "sha256", report["sha256"]]
    for command in rng.sample(REFUSED, len(REFUSED)):
        code, out, err = _reader(app, work, command.split())
        assert code == 2 and not out and "unsupported command" in err, command
    data = bytearray(app.read_bytes())
    with zipfile.ZipFile(app) as bundle:
        info = rng.choice([i for i in bundle.infolist()[1:] if i.file_size])
    data[info.header_offset + 30 + len(info.filename) + rng.randrange(info.file_size)] ^= 1 << rng.randrange(8)
    broken = work / "broken" / "reader.pyz"
    broken.write_bytes(data)
    code, out, err = _reader(broken, work, ["regrade-diff", "--help"])
    assert code == 2 and not out and "integrity check failed" in err, info.filename
    broken.write_bytes(app.read_bytes()[:rng.randrange(64, len(data) - 1)])
    code, out, _ = _reader(broken, work, ["--version"], clean=False)
    assert code != 0 and not out
    assert _same(app, work, ["handoff-audit", "--demo", "--json"]) == 0


def _receipts(app: Path, work: Path, rng: random.Random, seed: int) -> None:
    before, after, review = work / "before.jsonl", work / "after.jsonl", work / "review.jsonl"
    for path, rows in ((before, [regrade_diff._receipt(i, i // 2, "old") for i in range(4)]),
                       (after, [regrade_diff._receipt(i, i % 2, "new") for i in range(4)])):
        path.write_text("".join(canon(row) + "\n" for row in rng.sample(rows, len(rows))), encoding="utf-8")
    poison = work / "poison"
    for package in ("repo_suites", "tidegauge"):
        (poison / package).mkdir(parents=True)
        (poison / package / "__init__.py").write_text("raise SystemExit(97)\n", encoding="utf-8")
    for args in (["regrade-diff", str(before), str(after), "--json"], ["regrade-diff", str(before), str(after)]):
        assert _same(app, work, args) == 0 and _same(app, work, args, poison=poison) == 0
    identity = hashlib.sha256(f"eval-reader-{seed}".encode()).hexdigest()
    rows = [review_report._dst_trial(i, seed, identity) for i in range(1, 7)]
    review.write_text("".join(canon(row) + "\n" for row in rng.sample(rows, len(rows))), encoding="utf-8")
    assert _same(app, work, ["review-report", str(review), "--json"]) == 0
    assert _same(app, work, ["review-report", str(review)]) == 0
    rows.pop(rng.randrange(len(rows)))
    review.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    assert _same(app, work, ["review-report", str(review), "--json"]) == 2
    before.write_bytes(b'{"schema":1,"schema":2}\n')
    assert _same(app, work, ["regrade-diff", str(before), str(after)]) == 2
    assert _same(app, work, ["review-report", str(work / "missing.jsonl")]) == 2


def _digests(trial: Path) -> dict[str, str]:
    files = sorted(p for p in trial.rglob("*") if p.is_file())
    assert len(files) <= 64
    return {str(p.relative_to(trial)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def _saved_runs(app: Path, work: Path, rng: random.Random) -> None:
    (work / "saved").mkdir()
    trial = _handoff_demo.build(work / "saved")
    original = _digests(trial)
    _same(app, work, ["handoff-audit", str(trial), "--json"])
    _same(app, work, ["handoff-audit", str(trial), "--through-event", "15"])
    assert _digests(trial) == original
    for fault in rng.sample(RUN_FAULTS, len(RUN_FAULTS)):
        copy = work / fault / trial.name
        shutil.copytree(trial, copy)
        events = copy / "events.jsonl"
        data = bytearray(events.read_bytes())
        if fault == "missing_bundle":
            (copy / "repo.bundle").unlink()
        elif fault == "truncated_events":
            events.write_bytes(data[:rng.randrange(1, len(data) - 1)])
        elif fault == "flipped_event_byte":
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(7)
            events.write_bytes(data)
        else:
            (copy / "task.json").write_text("{}", encoding="utf-8")
        code, out, _ = _reader(app, work, ["handoff-audit", str(copy), "--json"])
        report = json.loads(out)
        assert code == 2 and report["runs_by_status"] == {"unmeasured": 1} and report["completions"] == 0, fault
        assert _same(app, work, ["handoff-audit", str(copy), "--json"]) == 2


def _harbor(app: Path, work: Path, rng: random.Random) -> None:
    stall = rng.choice(sim_fixture.STALL_CHOICES)
    job, arm = work / "harbor" / "health", work / "harbor" / "arm"
    job.parent.mkdir()
    sim_fixture.write_health_job(job, sim_fixture.health_plan(rng, stall))
    sim_fixture.write_arm(arm, sim_fixture.draw(rng, [0.5] * 4, [2] * 4), rng.choice((0, 2, 3)))
    for args in (["audit", str(job), "--stall-seconds", str(stall), "--json"], ["audit", str(job)],
                 ["score", str(arm), "--json"], ["audit", str(work / "harbor" / "absent")]):
        _same(app, work, ["tidegauge", *args], gauge_cli.main)


def run(seed: int, root: Path) -> None:
    rng, work = random.Random(seed), root / str(seed)
    for name in ("cwd", "tmp", "home", "broken"):
        (work / name).mkdir(parents=True)
    app, report = _build(work)
    _front(app, work, report, rng)
    _receipts(app, work, rng, seed)
    _saved_runs(app, work, rng)
    _harbor(app, work, rng)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay seeded simulations of the offline eval reader.")
    parser.add_argument("--seed", type=int, action="append", help="replay this seed instead of the recorded seeds")
    seeds = tuple(parser.parse_args(argv).seed or SEEDS)
    assert 1 <= len(seeds) <= 64
    tempfile.tempdir = os.path.realpath(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="eval-reader-sim-") as raw:
        root = Path(raw).resolve()
        assert not root.is_relative_to(ROOT)
        for seed in seeds:
            run(seed, root)
            print(f"seed {seed} ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
