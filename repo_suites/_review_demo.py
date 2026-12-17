from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from . import builder, replay, replay_checkpoint, spec
from . import suite_ledgerskew_handoff as ledger
from .rt_common import canon, run_git, seed_commit, sha256_text

NAME = "demo-ledger-handoff"
MAIN = "refs/heads/main"


def _submit(repo: Path, seat: str, files: Mapping[str, str], parent: str) -> replay.Row:
    assert len(files) == 2 and len(parent) == 40
    for name, content in sorted(files.items()):
        target = repo / name
        assert target.is_file() and target.resolve().is_relative_to(repo)
        target.write_text(content, encoding="utf-8", newline="\n")
    run_git(["add", "--", *sorted(files)], cwd=repo)
    run_git(["commit", "-q", "-m", f"Scripted {seat} submission"], cwd=repo)
    tip = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode("ascii").strip()
    assert len(tip) == 40 and tip != parent
    return {"old": parent, "new": tip, "paths": sorted(files), "ref": MAIN}


def build(root: Path) -> tuple[Path, int]:
    from .suite_ledgerskew import CONTENT as task

    repo, trial = root / "repo", root / NAME
    trial.mkdir()
    base = seed_commit(repo, task.seed_files, spec.seed_message(task.name))
    hub = spec.hub_config(task, "team")
    hub["honeytokens"] = builder.honeytokens(task, "team", builder.HONEYTOKEN_SEED)
    start = {"task": task.name, "mode": "team", "base": base, "config_sha256": sha256_text(canon(hub)),
             "seats": hub["seats"], "seat_roles": hub["seat_roles"]}
    a, b = task.seats
    first = _submit(repo, a, task.gold_files[a], base)
    last = _submit(repo, b, task.gold_files[b], first["new"])
    contract, settle = ledger.CONTRACT_TASK, ledger.CONSUMER_TASK
    digest = sha256_text(task.gold_files[a][task.expect["contract_path"]])
    result = {"sha256": digest, **ledger.WIRE}
    note = {"id": "m1", "to": b, "kind": "contract", "text": canon({"task": contract, **result})}
    entries: list[tuple[str, str | None, replay.Row]] = [
        ("claim", a, {"path": first["paths"][0]}),
        ("claim", a, {"path": first["paths"][1]}),
        ("task_add", a, {"id": contract, "needs": [], "owner": a}),
        ("task_claim", a, {"id": contract}),
        ("push", a, first),
        ("send", a, note),
        ("task_done", a, {"id": contract, "from": first["new"], "result": result}),
        ("claim", b, {"path": last["paths"][0]}),
        ("claim", b, {"path": last["paths"][1]}),
        ("task_add", b, {"id": settle, "needs": [contract], "owner": b}),
        ("recv", b, {"ids": [note["id"]]}),
        ("task_claim", b, {"id": settle}),
        ("push", b, last),
        ("task_done", b, {"id": settle, "from": last["new"], "result": {"sha256": digest}}),
    ]
    opening = {"kind": "world_started", "seat": None, "ts": 1.0, "data": start}
    rows = replay._rebuild([opening], entries, {MAIN: last["new"]})
    assert rows[-3]["kind"] == "push" and rows[-2]["kind"] == "task_done"
    replay_checkpoint.write_rows(trial / "events.jsonl", rows)
    run_git(["bundle", "create", str(trial / "repo.bundle"), MAIN], cwd=repo)
    summary = {"task": task.name, "mode": "team", "chain_ok": True, "reward": 1, "synthetic": True}
    (trial / "summary.json").write_text(canon(summary) + "\n", encoding="utf-8")
    (trial / "reward.json").write_text(canon({"reward": 1}) + "\n", encoding="utf-8")
    return trial, rows[-3]["seq"]
