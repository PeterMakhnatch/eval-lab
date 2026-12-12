from __future__ import annotations

import random
import shutil
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .replay_checkpoint import (
    IV_KEYS,
    MAIN,
    Entry,
    Row,
    chain_rows,
    checkpoint_at,
    file_sha256,
    fork_with_intervention,
    inspect_run,
    main,
    run_seats,
    write_rows,
)
from .rt_common import canon, git_env, read_chain, run_git, seed_commit

SEEDS = tuple(range(1, 17))
MAX_FILES = 20_000


def source_digest(run_dir: Path) -> dict[str, str]:
    paths = sorted(run_dir.rglob("*"))
    assert len(paths) <= MAX_FILES, run_dir
    return {path.relative_to(run_dir).as_posix(): "link" if path.is_symlink() else file_sha256(path)
            for path in paths if path.is_symlink() or path.is_file()}


def _snap(world: Mapping[str, Any]) -> dict[str, Any]:
    pending = sorted((mid for box in world["inbox"].values() for mid in box), key=lambda mid: int(mid[1:]))
    return {"files": dict(world["files"]), "pending": pending, "claims": sorted(world["claims"]), "task": world["task"]}


def _push(work: Path, world: dict[str, Any], rng: random.Random, seat: str, step: int) -> tuple[str, dict[str, Any]]:
    path = rng.choice((f"src/{seat}.py", "src/shared.py", "README.md"))
    if path == "README.md" and path in world["files"] and rng.random() < 0.5:
        (work / path).unlink()
        world["files"].pop(path)
    else:
        world["files"][path] = f"{seat}-{step}-{rng.randrange(1000)}\n"
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(world["files"][path], encoding="utf-8")
    env = git_env(seat, f"{seat}@repo-suites.invalid")
    run_git(["add", "-A"], cwd=work, env=env)
    run_git(["commit", "-q", "-m", f"{seat} step {step}"], cwd=work, env=env)
    old, world["tip"] = world["tip"], run_git(["rev-parse", "HEAD"], cwd=work).stdout.decode().strip()
    return "push", {"ref": MAIN, "old": old, "new": world["tip"], "paths": [path]}


def _action(work: Path, world: dict[str, Any], rng: random.Random, seat: str, step: int) -> tuple[str, dict[str, Any]] | None:
    choice = rng.randrange(6)
    if choice <= 1:
        return _push(work, world, rng, seat, step)
    if choice == 2:
        world["msg"] += 1
        target = rng.choice([other for other in sorted(world["inbox"]) if other != seat])
        world["inbox"][target].append(f"m{world['msg']}")
        return "send", {"id": f"m{world['msg']}", "to": target, "kind": "note", "text": f"note {step} from {seat}"}
    if choice == 3 and world["inbox"][seat]:
        ids, world["inbox"][seat] = world["inbox"][seat], []
        return "recv", {"ids": ids}
    if choice == 4:
        claim = (seat, f"src/{seat}.py")
        kind = "release" if claim in world["claims"] else "claim"
        world["claims"].discard(claim) if kind == "release" else world["claims"].add(claim)
        return kind, {"path": claim[1]}
    if choice == 5 and world["task"] == ["open", None]:
        world["task"] = ["claimed", seat]
        return "task_claim", {"id": "t1"}
    if choice == 5 and world["task"] == ["claimed", seat]:
        world["task"] = ["done", seat]
        return "task_done", {"id": "t1", "from": world["tip"], "result": {}}
    return None


def make_run(run_dir: Path, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    seats = ["a", "b", "c"][: 2 + seed % 2]
    files = {"README.md": f"seed {seed}\n", "src/shared.py": "VALUE = 0\n"}
    work = run_dir.parent / (run_dir.name + ".work")
    base = seed_commit(work, files, "seed")
    world = {"files": dict(files), "inbox": {seat: [] for seat in seats}, "claims": set(), "task": ["open", None],
             "msg": 0, "tip": base}
    entries: list[Entry] = [(None, 1.0, "world_started", None, {"base": base, "seats": seats, "task": "dst"}),
                            (None, 1.5, "task_add", None, {"id": "t1", "needs": [], "owner": None})]
    snaps = [_snap(world)] * 3
    for step in range(rng.randint(12, 18)):
        seat = rng.choice(seats)
        action = _action(work, world, rng, seat, step)
        if action is not None:
            entries.append((None, 2.0 + step, action[0], seat, action[1]))
            snaps.append(_snap(world))
    entries.append((None, 99.0, "world_closed", None, {"refs": {MAIN: world["tip"]}, "service": {}}))
    snaps.append(_snap(world))
    run_dir.mkdir(parents=True)
    write_rows(run_dir / "events.jsonl", chain_rows(entries))
    run_git(["bundle", "create", str(run_dir / "repo.bundle"), "--all"], cwd=work)
    shutil.rmtree(work)
    (run_dir / "summary.json").write_text(canon({"reward": 1.0, "seed": seed}) + "\n", encoding="utf-8")
    (run_dir / "a.stdout.log").write_text(f"seat log {seed}\n", encoding="utf-8")
    assert len(snaps) == len(entries) + 1
    return snaps


def _files(repo: Path) -> dict[str, str]:
    paths = sorted(repo.rglob("*"))
    assert len(paths) <= MAX_FILES
    return {path.relative_to(repo).as_posix(): path.read_text(encoding="utf-8") for path in paths
            if path.is_file() and path.relative_to(repo).parts[0] != ".git"}


def _checkpoint(run: Path, out: Path, seq: int, snap: Mapping[str, Any]) -> dict[str, Any]:
    manifest = checkpoint_at(run, out, seq)
    assert _files(out / "repo") == snap["files"], (seq, snap["files"])
    assert sorted(manifest["tree"]) == sorted(snap["files"])
    assert [message["id"] for message in manifest["pending"]] == snap["pending"]
    assert [(claim["seat"], claim["path"]) for claim in manifest["claims"]] == snap["claims"]
    tasks = {task["id"]: [task["state"], task["claimed_by"]] for task in manifest["tasks"]}
    assert tasks.get("t1", ["open", None]) == snap["task"]
    assert read_chain(out / "events.jsonl")[0] == read_chain(run / "events.jsonl")[0][:seq]
    return manifest


def _interventions(rng: random.Random, rows: Sequence[Row], seed: int) -> list[tuple[int, dict[str, Any]]]:
    seats, count = run_seats(rows), len(rows)
    sends = [row for row in rows if row["kind"] == "send"]
    pushes = [row for row in rows if row["kind"] == "push"]
    plans = [(rng.randint(1, count), {"kind": "mute_seat", "seat": rng.choice(seats)}),
             (rng.randint(1, count + 1), {"kind": "inject_message", "from": seats[0], "to": seats[-1], "text": f"fix {seed}"})]
    if sends:
        plans.append((rng.choice(sends)["seq"], {"kind": "drop_message"}))
    if pushes:
        push = rng.choice(pushes)
        files = {f"src/{push['seat']}.py": f"swapped {seed}\n"}
        swap = {"kind": "swap_commit", "seat": push["seat"], "files": files, "mode": rng.choice(("overlay", "replace"))}
        plans.append((max(1, push["seq"] - rng.randrange(3)), swap))
    return plans


def _effect(root: Path, manifest: Mapping[str, Any], rows: Sequence[Row], final: Mapping[str, Any],
            snaps: Sequence[Mapping[str, Any]]) -> None:
    iv, keep = manifest["intervention"], manifest["keep_prefix"]
    fork_rows = read_chain(root / "f1" / "events.jsonl")[0]
    files = _files(root / "f1-final" / "repo")
    seat = iv.get("seat") or iv.get("from")
    for other in sorted({row["seat"] for row in rows if row["seat"]} - {seat}):
        assert files.get(f"src/{other}.py") == snaps[-1]["files"].get(f"src/{other}.py"), other
    if iv["kind"] == "mute_seat":
        assert not any(row["seat"] == seat for row in fork_rows[keep:])
        assert files.get(f"src/{seat}.py") == snaps[keep]["files"].get(f"src/{seat}.py")
    elif iv["kind"] == "drop_message":
        assert not any(row["data"].get("id") == iv["id"] or iv["id"] in row["data"].get("ids", []) for row in fork_rows)
        assert iv["id"] not in [message["id"] for message in final["pending"] + final["delivered"]]
    elif iv["kind"] == "inject_message":
        injected = fork_rows[manifest["seq"] - 1]
        assert injected["kind"] == "send" and injected["seat"] == seat and injected["data"]["id"] == iv["id"]
        assert manifest["inserted"] == [manifest["seq"]] and iv["id"] in [message["id"] for message in final["pending"]]
    else:
        target = next(fork for orig, fork in manifest["seq_map"]
                      if orig >= manifest["seq"] and rows[orig - 1]["kind"] == "push" and rows[orig - 1]["seat"] == seat)
        swapped = checkpoint_at(root / "f1", root / "f1-swap", target)
        assert _files(root / "f1-swap" / "repo")[f"src/{seat}.py"] == iv["files"][f"src/{seat}.py"]
        assert swapped["commit"] in manifest["commit_map"].values()


def _fork(run: Path, root: Path, seq: int, iv: dict[str, Any], snaps: Sequence[Mapping[str, Any]]) -> str:
    rows = read_chain(run / "events.jsonl")[0]
    first = fork_with_intervention(run, root / "f1", seq, iv)
    second = fork_with_intervention(run, root / "f2", seq, iv)
    assert first == second
    for name in ("events.jsonl", "fork_manifest.json"):
        assert (root / "f1" / name).read_bytes() == (root / "f2" / name).read_bytes(), name
    fork_rows, error = read_chain(root / "f1" / "events.jsonl")
    assert not error and fork_rows[: first["keep_prefix"]] == rows[: first["keep_prefix"]]
    final = checkpoint_at(root / "f1", root / "f1-final", len(fork_rows))
    assert final["commit"] == first["refs"][MAIN] == first["bundle_heads"][MAIN]
    _effect(root, first, rows, final, snaps)
    return iv["kind"]


def _seed(root: Path, seed: int) -> list[str]:
    run = root / "run"
    snaps = make_run(run, seed)
    before = source_digest(run)
    rows = read_chain(run / "events.jsonl")[0]
    assert inspect_run(run)["kinds"]["world_closed"] == 1
    rng = random.Random(seed * 7919)
    seq = rng.randint(0, len(rows))
    _checkpoint(run, root / "cp", seq, snaps[seq])
    _checkpoint(run, root / "cp-end", len(rows), snaps[-1])
    plans = _interventions(rng, rows, seed)
    kinds = [_fork(run, root / f"iv{index}", at, iv, snaps) for index, (at, iv) in enumerate(plans)]
    assert source_digest(run) == before
    return kinds


def _expect(call: Callable[[], Any]) -> None:
    try:
        call()
    except ValueError:
        return
    raise AssertionError(call)


def _exit(argv: Sequence[str], code: int) -> str:
    stdout, stderr = StringIO(), StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            main(argv)
    except SystemExit as exc:
        assert exc.code == code, (argv, exc.code, stderr.getvalue())
    else:
        raise AssertionError(argv)
    assert "Traceback" not in stderr.getvalue()
    return stdout.getvalue()


def _faults(root: Path) -> None:
    run = root / "run"
    make_run(run, 99)
    before = source_digest(run)
    rows = read_chain(run / "events.jsonl")[0]
    (root / "full").mkdir()
    (root / "full" / "x").write_text("x", encoding="utf-8")
    _expect(lambda: checkpoint_at(run, run / "inside", 1))
    _expect(lambda: checkpoint_at(run, root / "full", 1))
    for seq in (-1, len(rows) + 1, True):
        _expect(lambda seq=seq: checkpoint_at(run, root / "bad-seq", seq))
    bad = ({"kind": "nope"}, {"kind": "mute_seat", "seat": "zz"}, {"kind": "mute_seat", "seat": "a", "x": 1},
           {"kind": "inject_message", "from": "a", "to": "a", "text": "x"}, {"kind": "drop_message"},
           {"kind": "swap_commit", "seat": "a", "files": {"../x": "y"}}, {"kind": "swap_commit", "seat": "a", "files": {}})
    for iv in bad:
        _expect(lambda iv=iv: fork_with_intervention(run, root / "bad-iv", 1, iv))
    tampered = root / "tampered"
    shutil.copytree(run, tampered)
    lines = (tampered / "events.jsonl").read_text(encoding="utf-8").splitlines(keepends=True)
    (tampered / "events.jsonl").write_text(lines[0].replace('"dst"', '"tampered"') + "".join(lines[1:]), encoding="utf-8")
    _expect(lambda: checkpoint_at(tampered, root / "t-out", 1))
    (tampered / "events.jsonl").write_text("".join(lines), encoding="utf-8")
    (tampered / "repo.bundle").unlink()
    _expect(lambda: inspect_run(tampered))
    assert source_digest(run) == before and not (root / "bad-seq").exists() and not (root / "bad-iv").exists()


def _cli(root: Path) -> None:
    run = root / "run"
    make_run(run, 5)
    before = source_digest(run)
    with redirect_stdout(StringIO()) as output:
        assert main(["inspect", str(run), "--json"]) == 0
    assert output.getvalue() == canon(inspect_run(run)) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["checkpoint", str(run), "--seq", "3", "--out", str(root / "cp"), "--json"]) == 0
    assert output.getvalue() == (root / "cp" / "checkpoint.json").read_text(encoding="utf-8")
    mute = canon({"kind": "mute_seat", "seat": "a"})
    with redirect_stdout(StringIO()) as output:
        assert main(["fork", str(run), "--seq", "2", "--out", str(root / "fork"), "--intervention", mute]) == 0
    assert output.getvalue().startswith(f"run: {run.resolve()}\n")
    assert _exit(["--help"], 0).startswith("usage: python -m repo_suites replay")
    for argv in (["checkpoint", str(run), "--seq", "x", "--out", str(root / "x")], ["inspect", str(root / "absent")],
                 ["fork", str(run), "--seq", "1", "--out", str(root / "y"), "--intervention", "{bad"], []):
        _exit(argv, 2)
    assert source_digest(run) == before


def run_scenarios(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for seed in SEEDS:
        for kind in _seed(root / f"seed-{seed}", seed):
            counts[kind] = counts.get(kind, 0) + 1
    assert set(counts) == set(IV_KEYS) and min(counts.values()) >= len(SEEDS) // 2, counts
    _faults(root / "faults")
    _cli(root / "cli")
