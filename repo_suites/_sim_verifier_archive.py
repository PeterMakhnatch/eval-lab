from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import random
import stat
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import builder, cli, docker_smoke, harness, runner
from . import verifier_archive as archive
from .rt_common import canon

SEED = 26121723
SECRET = "synthetic-private-value"


def _refuse(fn: Any, *args: Any) -> None:
    try:
        fn(*args)
    except archive.ArchiveError as exc:
        assert SECRET not in str(exc)
        return
    raise AssertionError(f"seed {SEED} accepted unsafe verifier data")


def _stamp(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size, info.st_nlink


def _save(path: Path, data: dict[str, Any]) -> None:
    path.write_text(canon(data) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _run_check(store: Path, summary: Path, status: str) -> None:
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc = archive.main(["--store", str(store), "--summary", str(summary), "--json"])
    result = json.loads(out.getvalue())
    assert result["status"] == status and rc == (0 if status == "verified" else 2)
    assert SECRET not in out.getvalue() and str(store) not in out.getvalue()
    if rc == 0:
        assert result["files"] == 8 and 0 < result["bytes"] <= archive.MAX_INPUT


def _bad_paths(plan: archive.Plan, rng: random.Random) -> None:
    root, store, tests = plan.store.parent, plan.store, plan.tests
    checkout, used, public = root / "checkout", root / "used", root / "public"
    for path in (checkout, used, public):
        path.mkdir(mode=0o700)
    (checkout / ".git").mkdir()
    (used / "private").write_text(SECRET, encoding="utf-8")
    public.chmod(0o777)
    (root / "alias").symlink_to(store)
    (root / "alias-parent").symlink_to(root)
    paths = [root, tests, tests / "inside", root / "mounts" / "seat", root / "runs" / "grader", checkout / "data",
             store / "nested", used, root / "alias", root / "alias-parent" / "child", public, public / "nested",
             root / "used" / ".." / "child", root / "db", root / "script"]
    rng.shuffle(paths)
    for path in paths:
        _refuse(archive.prepare, path, tests, asdict(plan.anchor), plan.excluded)
    assert not (root / "child").exists() and not (store / "nested").exists()
    assert [p.name for p in used.iterdir()] == ["private"] and not (checkout / "data").exists()
    assert not (root / "runs" / "grader").exists()
    inode = archive._inode
    with patch.object(archive, "_inode", side_effect=lambda p: inode(store) if p == root / "runs" else inode(p)):
        _refuse(archive.capture, plan)
    with patch.object(archive.os, "geteuid", return_value=os.geteuid() + 1):
        _refuse(archive.capture, plan)
    with patch.object(archive, "MAX_STORE", 1):
        _refuse(archive.prepare, store, tests, asdict(plan.anchor), plan.excluded)
    with patch.object(archive, "MAX_FILE", 1):
        _refuse(archive.capture, plan)
    assert {p.name for p in store.iterdir()} == {archive.MARKER}


def _input_faults(plan: archive.Plan, rng: random.Random) -> None:
    paths = [plan.tests / name for name in archive.FILES]
    rng.shuffle(paths)
    for path in paths:
        before = path.read_bytes()
        path.write_bytes(before + b"\n")
        _refuse(archive.capture, plan)
        path.write_bytes(before)
        assert not (plan.store / plan.anchor.name).exists()
    gates = plan.tests / "gates.py"
    moved = gates.with_name("saved.py")
    gates.rename(moved)
    gates.symlink_to(moved)
    _refuse(archive.capture, plan)
    gates.unlink()
    gates.hardlink_to(moved)
    _refuse(archive.capture, plan)
    gates.unlink()
    os.mkfifo(gates)
    _refuse(archive.capture, plan)
    gates.unlink()
    gates.write_bytes(b"st-" + b"a" * 40)
    _refuse(archive._staged, plan.tests)
    gates.unlink()
    moved.rename(gates)
    package = plan.tests / "repo_suites"
    original = package.with_name("original")
    package.rename(original)
    package.symlink_to(original)
    _refuse(archive.capture, plan)
    package.unlink()
    original.rename(package)
    assert not (plan.store / plan.anchor.name).exists()


def _publish_faults(plan: archive.Plan, rng: random.Random) -> None:
    store = plan.store
    locked = os.open(store, archive.DIRECTORY)
    try:
        fcntl.flock(locked, fcntl.LOCK_EX)
        _refuse(archive.capture, plan)
    finally:
        os.close(locked)
    moved = store.with_name("previous")
    store.rename(moved)
    store.mkdir(mode=0o700)
    _refuse(archive.capture, plan)
    assert not list(store.iterdir())
    store.rmdir()
    moved.rename(store)
    phases = ["fsync", "link"]
    rng.shuffle(phases)
    for phase in phases:
        with patch.object(archive.os, phase, side_effect=OSError(SECRET)):
            _refuse(archive.capture, plan)
        assert {p.name for p in store.iterdir()} == {archive.MARKER}
    with patch.object(archive, "MAX_OBJECTS", 0):
        _refuse(archive.capture, plan)
    stale = store / (".partial-" + rng.randbytes(16).hex())
    stale.touch(mode=0o600)
    assert archive.capture(plan) == plan.anchor.verifier_sha256
    assert stale.stat().st_size == 0
    target = store / plan.anchor.name
    expected = _stamp(target)
    with patch.object(archive.os, "link", side_effect=AssertionError("rewrote a complete archive")):
        assert archive.capture(plan) == plan.anchor.verifier_sha256
    assert _stamp(target) == expected and stat.S_IMODE(target.stat().st_mode) == 0o600 and target.stat().st_nlink == 1
    assert stat.S_IMODE(store.stat().st_mode) == 0o700


def _store_faults(plan: archive.Plan, summary: Path) -> None:
    store, target = plan.store, plan.store / plan.anchor.name
    data = target.read_bytes()
    target.write_bytes(data[:100])
    for fn in (archive.require_existing, archive.capture):
        _refuse(fn, plan)
    _run_check(store, summary, "unverified")
    assert target.read_bytes() == data[:100]
    target.write_bytes(data)
    for path, bad, good in ((store, 0o750, 0o700), (target, 0o640, 0o600), (store / archive.MARKER, 0o644, 0o600)):
        path.chmod(bad)
        _refuse(archive.verify, store, summary)
        path.chmod(good)
    outside = store.with_name("hardlink")
    outside.hardlink_to(target)
    _refuse(archive.verify, store, summary)
    outside.unlink()
    target.rename(outside)
    target.symlink_to(outside)
    _refuse(archive.verify, store, summary)
    _refuse(archive.capture, plan)
    target.unlink()
    outside.rename(target)
    stray = store / "stray"
    stray.write_text(SECRET, encoding="utf-8")
    _refuse(archive.verify, store, summary)
    stray.unlink()
    marker = store / archive.MARKER
    marker.write_bytes(b"x" * len(archive.FORMAT))
    _refuse(archive.capture, plan)
    marker.write_bytes(archive.FORMAT)
    link = store.with_name("summary-link")
    link.symlink_to(summary)
    _refuse(archive.verify, store, link)
    assert target.read_bytes() == data


def _forgeries(plan: archive.Plan, summary: Path, rng: random.Random) -> None:
    saved = asdict(plan.anchor)
    original = plan.store / plan.anchor.name
    data = original.read_bytes()
    for name in saved:
        _save(summary, {**saved, name: "../" + SECRET})
        _run_check(plan.store, summary, "unverified")
    _save(summary, {k: v for k, v in saved.items() if k != "verifier_archive_sha256"})
    _refuse(archive.verify, plan.store, summary)
    for prefix in ('{"mode":"solo",', '{"time":NaN,'):
        summary.write_text(prefix + canon(saved)[1:], encoding="utf-8")
        _refuse(archive.verify, plan.store, summary)
    cases = ["module", "checksum", "base64", "hidden", "extra", "fingerprint", "schema"]
    rng.shuffle(cases)
    for case in cases:
        obj = json.loads(data)
        files = obj["files"]
        if case == "checksum":
            files["hidden.json"]["sha256"] = "0" * 64
        elif case == "base64":
            files["hidden.json"]["base64"] += "!"
        elif case == "extra":
            files["../auth"] = files["gates.py"]
        elif case == "schema":
            obj["schema"] = 2
        elif case == "fingerprint":
            obj["verifier_sha256"] = "f" * 64
        else:
            payload = b'{"message":"changed"}' if case == "hidden" else b"raise AssertionError('must never run')\n"
            key = "hidden.json" if case == "hidden" else archive.MODULES["rt_verify.py"]
            files[key] = {"base64": base64.b64encode(payload).decode(), "sha256": hashlib.sha256(payload).hexdigest()}
        forged = (canon(obj) + "\n").encode()
        different = hashlib.sha256(forged).hexdigest()
        target = plan.store / f"{plan.anchor.verifier_sha256}.{different}.json"
        target.write_bytes(forged)
        target.chmod(0o600)
        _save(summary, {**saved, "verifier_archive_sha256": different})
        _run_check(plan.store, summary, "unverified")
        target.unlink()
        assert original.read_bytes() == data
    _save(summary, saved)
    _run_check(plan.store, summary, "verified")


def _normalize(plan: archive.Plan, summary: Path) -> None:
    config = plan.tests / "verify_config.json"
    original = config.read_bytes()
    parsed = json.loads(original)
    first = parsed["checks"][0]
    seconds = float(first["timeout_sec"])
    first["timeout_sec"] = int(seconds) if seconds.is_integer() else str(seconds)
    config.write_text(canon(parsed), encoding="utf-8")
    assert original != config.read_bytes() and builder.staged_verifier_sha256(plan.tests) == plan.anchor.verifier_sha256
    _refuse(archive.capture, plan)
    variant = archive.prepare(plan.store, plan.tests, asdict(plan.anchor), plan.excluded)
    assert archive.capture(variant) == plan.anchor.verifier_sha256
    assert variant.anchor.verifier_archive_sha256 != plan.anchor.verifier_archive_sha256
    assert len(list(plan.store.glob("*.json"))) == 2
    _run_check(plan.store, summary, "verified")
    _save(summary, asdict(variant.anchor))
    _run_check(plan.store, summary, "verified")
    config.write_bytes(original)
    _save(summary, asdict(plan.anchor))


def _scenario(root: Path, rng: random.Random) -> None:
    mounts, runs, store = root / "mounts", root / "runs", root / "private"
    mounts.mkdir(mode=0o700)
    runs.mkdir(mode=0o700)
    task = next(t for t in builder.all_contents() if "solo" in t.modes)
    trial = runner._make_trial(mounts, task, "solo", "rs-verifier-archive")
    tests, summary = trial.task_dir / "tests", runs / "summary.json"
    expected = {"task": task.name, "mode": "solo", "verifier_sha256": builder.staged_verifier_sha256(tests)}
    for rel in (".env", "repo_suites/unused.py", "tokens", "other"):
        (tests / rel).write_text(SECRET, encoding="utf-8")
    plan = archive.prepare(store, tests, expected, (mounts, runs, root / "db", root / "script"))
    _save(summary, asdict(plan.anchor))
    _bad_paths(plan, rng)
    _input_faults(plan, rng)
    _publish_faults(plan, rng)
    saved = store / plan.anchor.name
    files = json.loads(saved.read_bytes())["files"]
    assert set(files) == set(archive.FILES)
    for name, entry in files.items():
        raw = base64.b64decode(entry["base64"], validate=True)
        assert raw == (tests / name).read_bytes() and hashlib.sha256(raw).hexdigest() == entry["sha256"]
        assert all(token.encode() not in raw for token in (*trial.tokens, SECRET))
    before = _stamp(saved)
    with patch.object(docker_smoke, "_run", side_effect=AssertionError("offline verification started Docker")):
        _run_check(store, summary, "verified")
        assert before == _stamp(saved)
        _store_faults(plan, summary)
        _forgeries(plan, summary, rng)
        _normalize(plan, summary)
    assert set(p.name for p in runs.iterdir()) == {"summary.json"}


class _Trial:
    def __init__(self, root: Path, rng: random.Random) -> None:
        self.store = root / "vault"
        self.runs = root / "runs"
        self.case = ""
        self.image = "sha256:" + rng.randbytes(32).hex()
        self.grades = self.launches = self.lookups = 0
        self.task = next(task for task in builder.all_contents() if "solo" in task.modes)
        self.container = ""

    def seat(self, run: runner._Run) -> dict[str, Any]:
        self.launches += 1
        self.container = run.trial.verifier
        model = run.seat_models["solo"]
        run.results["solo"] = {"seat": "solo", "model": model, "harness": harness.split_spec(model)[0], "exit_code": 0}
        return run.results

    def collect(self, trial: docker_smoke.Trial) -> None:
        if self.case == "before":
            (trial.task_dir / "tests/gates.py").write_text(SECRET, encoding="utf-8")

    def grade(self, trial: docker_smoke.Trial) -> tuple[float, dict[str, Any]]:
        self.grades += 1
        if self.case == "disabled":
            assert not self.store.exists()
        else:
            fingerprint = builder.staged_verifier_sha256(trial.task_dir / "tests")
            assert len(list(self.store.glob(f"{fingerprint}.*.json"))) == 1
        if self.case == "after":
            (trial.task_dir / "tests/hidden.json").write_text(SECRET, encoding="utf-8")
        return 1.0, {}

    def inspect(self, argv: list[str], *, timeout: float, check: bool) -> subprocess.CompletedProcess[str]:
        self.lookups += 1
        assert not check and 0 < timeout <= 10
        assert argv == ["docker", "container", "inspect", "--format", "{{.Image}}", self.container]
        if self.case == "timeout":
            raise RuntimeError(SECRET)
        value = "untrusted-tag" if self.case == "tag" else self.image
        return subprocess.CompletedProcess(argv, int(self.case == "failed"), value + "\n", SECRET)

    def run(self, case: str, *, store: Path | None = None, status: int = 0) -> dict[str, Any]:
        self.case = case
        args = ["run", "--task", self.task.name, "--mode", "solo", "--label", case, "--seat-model", "example",
                "--out-root", str(self.runs), "--skip-existing", "--omp-overlay", ""]
        if store is not None:
            args += ["--verifier-archive", str(store)]
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(args)
        assert rc == status and SECRET not in out.getvalue() + err.getvalue(), (SEED, case, rc)
        assert str(self.store) not in out.getvalue()
        if status == 2:
            assert not out.getvalue() and err.getvalue()
            return {}
        assert out.getvalue() == (self.runs / case / "summary.json").read_text(encoding="utf-8")
        return json.loads(out.getvalue())


def _runner(root: Path, rng: random.Random) -> None:
    machine = _Trial(root, rng)
    store = machine.store
    with (
        patch.object(runner, "_run_parallel", side_effect=machine.seat),
        patch.object(runner, "_snapshot"),
        patch.object(runner, "_scrubbed_env", return_value={}),
        patch.object(runner, "_maybe_ingest"),
        patch.object(harness, "seat_problems", return_value=[]),
        patch.object(docker_smoke, "_prepare"),
        patch.object(docker_smoke, "_start"),
        patch.object(docker_smoke, "_collect", side_effect=machine.collect),
        patch.object(docker_smoke, "_verify", side_effect=machine.grade),
        patch.object(docker_smoke, "_run", side_effect=machine.inspect),
        patch.object(docker_smoke, "_teardown", return_value=[]),
        patch.object(docker_smoke, "_stray", return_value=[]),
    ):
        disabled = machine.run("disabled")
        assert disabled["reward"] == 1.0 and "verifier_archive_sha256" not in disabled
        assert not machine.lookups and not store.exists()
        machine.run("unsafe", store=machine.runs / "leak", status=2)
        machine.run("disabled", store=store, status=2)
        assert machine.launches == 1 and not (machine.runs / "leak").exists()
        good = machine.run("enabled", store=store)
        assert good["reward"] == 1.0 and good["verifier_image_sha256"] == machine.image
        assert good["verifier_sha256"] == disabled["verifier_sha256"]
        assert good["run_options_sha256"] != disabled["run_options_sha256"]
        summary = machine.runs / "enabled" / "summary.json"
        _run_check(store, summary, "verified")
        assert machine.run("enabled", store=store) == good
        machine.run("enabled", store=root / "missing", status=2)
        assert (machine.launches, machine.grades, machine.lookups) == (2, 2, 1)
        cases = ["timeout", "tag", "failed", "before", "after"]
        rng.shuffle(cases)
        for case in cases:
            drift = case in {"before", "after"}
            saved = machine.run(case, store=store, status=int(drift))
            assert "verifier_image_sha256" not in saved
            if drift:
                assert saved["reward"] is None and saved["error"] and "verifier_archive_sha256" not in saved
            else:
                assert saved["reward"] == 1.0 and saved["verifier_archive_sha256"] == good["verifier_archive_sha256"]
            _run_check(store, summary, "verified")
        assert (machine.launches, machine.grades, machine.lookups) == (7, 6, 4)
        assert len(list(store.glob("*.json"))) == 1
        assert not list(machine.runs.rglob("hidden.json")) and not list(machine.runs.rglob("gates.py"))


def run_dst(root: Path) -> None:
    root = root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    rng = random.Random(SEED)
    with (
        patch.object(archive.secrets, "token_hex", side_effect=lambda n: rng.randbytes(n).hex()),
        patch.object(runner.time, "time", return_value=1_800_000_000.0),
        patch.object(runner.time, "monotonic", return_value=1.0),
    ):
        _scenario(root, rng)
        target = root / "integration"
        target.mkdir(mode=0o700)
        _runner(target, rng)
