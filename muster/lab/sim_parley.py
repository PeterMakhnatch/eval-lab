from __future__ import annotations

import json
import tomllib
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from muster import parley as game
from muster.tasks.parley import instances


def check(seed: int) -> None:
    rng = Random(seed)
    selected = game.CASES[seed % len(game.CASES)]
    original = instances.instances("storm-team9")[game.CASES.index(selected)]
    workload = game.signature(original)
    rows = list(game.cases(selected))
    assert len(rows) == 6
    for row in rng.sample(rows, len(rows)):
        assert game.signature(row) == workload
        assert game._complete(row) == game._complete(original)
        assert row["book"] == original["book"]
        assert len(row["real"]) in game.SIZES
        assert (row["late"] is None) == (row["facet"] == "early")
        assert game._trial(row, game._policy("oracle"), seed)["exact"]
        failure = game._trial(row, game._policy("blindready"), seed)
        assert failure["exact"] == (row["late"] is None)
        assert failure["stale"] == (row["late"] is not None)
        if row["late"]:
            assert failure["committed"] and failure["wrong"] == [original["late"]["ticket"]["item"]]
        idle = game._trial(row, game._policy("idle"), seed)
        assert not idle["exact"] and not idle["committed"] and len(idle["wrong"]) == 30
    for size in game.SIZES:
        before, after = [row for row in rows if len(row["real"]) == size]
        updates = {seat: list(queue) for seat, queue in after["queues"].items()}
        updates[after["late"]["seat"]].append(after["late"]["ticket"])
        assert updates == before["queues"] and after["batch_limits"] == before["batch_limits"]
        assert all(len(before["queues"][seat]) < len(game._complete(original)) for seat in updates) == (size > 1)
    if seed < 3:
        _export(selected, workload)


def _export(selected: str, workload: str) -> None:
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "tasks"
        assert game.export(root, selected) == 6
        for task in sorted(root.iterdir()):
            cfg = tomllib.loads((task / "task.toml").read_text())
            row = json.loads((task / "environment/world/instance.json").read_bytes())
            assert cfg["metadata"]["workload_sha256"] == workload == game.signature(row)
            assert set(cfg["agents"]) == set(row["real"])
            for seat in row["real"]:
                prompt = (task / "instructions" / f"{seat}.md").read_text()
                assert all(value not in prompt for value in row["tokens"].values())
                assert f'at most {row["batch_limits"][seat]} items' in prompt
        _host(root, selected)
        keep = root / "keep"
        keep.write_text("untouched")
        try:
            game.export(root, selected)
        except FileExistsError:
            assert keep.read_text() == "untouched"
        else:
            raise AssertionError("accepted an existing export path")


def _host(root: Path, selected: str) -> None:
    from muster.lab import hostjob

    with TemporaryDirectory() as tmp:
        out = Path(tmp)
        for row in game.cases(selected):
            seat_ids = row["real"]
            task = root / f'parley-{row["condition"]}-{selected}'
            trial = out / task.name
            (trial / "verifier").mkdir(parents=True)
            run = game.episode.run(game.lab, row, dict.fromkeys(seat_ids, "oracle"), game.RoundRobin())
            meta = dict(schema=hostjob.SCHEMA, error=None, condition=row["condition"], family=game.VERSION,
                        instance=selected, attempt=1, seats=seat_ids, exit_codes=dict.fromkeys(seat_ids, 0),
                        timed_out=dict.fromkeys(seat_ids, False), world_sha256=hostjob.world_hashes(task),
                        agent=dict(file="reference", name="oracle", about="", env_keys=[], pass_env=[]),
                        instruction_sha256={s: hostjob.sha256(task / "instructions" / f"{s}.md") for s in seat_ids},
                        rewards={k: round(v, 6) for k, v in run.rewards.items()}, reward=1.0)
            (trial / "host.json").write_text(json.dumps(meta))
            (trial / "result.json").write_text("{}")
            data = "".join(json.dumps(e) + "\n" for e in run.events)
            (trial / "verifier/events.jsonl").write_text(data)
        assert all(r["exact"] for r in game.score(out, selected)["trials"])
        target = out / f"parley-late-9-{selected}/host.json"
        good = json.loads(target.read_text())
        for bad in ({"instance": "wrong"}, {"reward": 0}, {"error": "timeout"}, {"attempt": 2},
                    {"world_sha256": {}}, {"instruction_sha256": {}}, {"timed_out": {"p1": True}}):
            target.write_text(json.dumps({**good, **bad}))
            try:
                game.score(out, selected)
            except ValueError:
                continue
            raise AssertionError("accepted an inconsistent trial")
