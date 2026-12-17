from __future__ import annotations

import contextlib
import io
import json
import random
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from . import builder, cli, harness

if TYPE_CHECKING:
    from . import runner


def _outcome(run: runner._Run) -> dict[str, Any]:
    from . import runner

    seats = {stem: {"seat": stem, "model": model, "harness": harness.split_spec(model)[0], "exit_code": 0}
             for stem, model in run.seat_models.items()}
    if run.orch_mode in runner.ORCHESTRATED:
        seats.pop("solo")
    if run.orch_mode in ("review-loop", "falsify-loop"):
        seats["pass2"] = {**seats["writer"], "seat": "pass2"}
    if run.orch_mode == "team-falsify":
        for stem in run.seats:
            seats[f"{stem}_pass2"] = {**seats[stem], "seat": f"{stem}_pass2"}
    return {"seats": seats, "error": None, "teardown_errors": [], "stray": [], "reward": 0.0,
            "details": {}, "interrupted": False, "verifier_sha256": builder.staged_verifier_sha256(run.trial.task_dir / "tests")}


def _invoke(args: list[str], *, refuse: bool = False) -> str:
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
        rc = cli.main(["run", *args])
    if refuse:
        assert rc == 2 and not out.getvalue() and "--label" in err.getvalue(), (rc, err.getvalue())
    else:
        assert rc == 0 and not err.getvalue(), (rc, err.getvalue())
    return out.getvalue()


def _scenario(root: Path, seed: int) -> None:
    from . import runner

    rng = random.Random(seed)
    task, other = [t for t in builder.all_contents() if "solo" in t.modes and "silent" in t.modes][:2]
    label = f"recorded-{seed}"
    overlay = root / "overlay.yml"
    overlay.write_text("mode: simulation\n", encoding="utf-8")
    args = ["--out-root", str(root), "--label", label, "--task", task.name, "--mode", "solo",
            "--seat-model", "example", "--extra-prompt", "private-directive", "--omp-overlay", str(overlay)]
    with (
        patch.object(runner, "_execute", side_effect=_outcome) as launch,
        patch.object(runner, "_scrubbed_env", return_value={}) as credentials,
        patch.object(harness, "seat_problems", return_value=[]),
        patch.object(runner, "_maybe_ingest") as ingest,
        patch.object(runner.secrets, "token_hex", return_value=f"{seed:016x}"),
        patch.object(runner.time, "monotonic", return_value=1.0),
    ):
        saved = _invoke([*args, "--skip-existing"])
        path = root / label / "summary.json"
        assert path.read_text(encoding="utf-8") == saved
        skip = [*args, "--skip-existing"]
        faults = [["--timeout", "31"], ["--mode", "sequential"], ["--seat-model", "codex:example"],
                  ["--extra-prompt", "different"], ["--seat-model", "other"], ["--no-scrub-env"], ["--task", other.name]]
        rng.shuffle(faults)
        for change in faults:
            _invoke([*skip, *change], refuse=True)
        assert _invoke([*skip, "--seat-model", "solo=omp:example", "--timeout", "540.00"]) == saved
        assert all(secret not in saved for secret in ("private-directive", str(root), "mode: simulation"))
        assert len(json.loads(saved)["run_options_sha256"]) == 64
        instructions = dict(task.instructions)
        instructions[task.seats[0]] += "\nChanged requirement."
        for variant in (replace(task, instructions=instructions), replace(task, gates_py=task.gates_py + "\n")):
            with patch.object(builder, "all_contents", return_value=(variant,)):
                _invoke(skip, refuse=True)
        overlay.write_text("mode: changed\n", encoding="utf-8")
        _invoke(skip, refuse=True)
        overlay.write_text("mode: simulation\n", encoding="utf-8")
        assert path.read_text(encoding="utf-8") == saved
        _arrivals(path, saved, skip)
        _history(path, saved, skip)
        assert launch.call_count == credentials.call_count == ingest.call_count == 1
        _scripted(root, task.name, task.seats)
        assert launch.call_count == credentials.call_count == ingest.call_count == 2
        for mode in (*runner.ORCHESTRATED, "team-falsify"):
            wrapped = ["--out-root", str(root), "--label", mode, "--task", task.name, "--mode", mode, "--seat-model", "example",
                       "--omp-overlay", ""]
            original = _invoke(wrapped)
            assert _invoke([*wrapped, "--skip-existing"]) == original
        assert launch.call_count == credentials.call_count == ingest.call_count == 6


def _arrivals(path: Path, saved: str, skip: list[str]) -> None:
    from . import runner

    waiting = path.parent.with_name("in-flight")
    for changed in (True, False):
        path.parent.rename(waiting)
        with patch.object(runner.fcntl, "flock", side_effect=lambda *_: waiting.rename(path.parent)) as acquire:
            result = _invoke([*skip, "--timeout", "91"] if changed else skip, refuse=changed)
            assert acquire.call_count == 1 and (changed or result == saved)
        assert path.read_text(encoding="utf-8") == saved


def _scripted(root: Path, task: str, seats: tuple[str, ...]) -> None:
    replies = root / "replies.json"
    replies.write_text('["simulated-reply"]', encoding="utf-8")
    alias = root / "alternate.json"
    alias.write_bytes(replies.read_bytes())
    base = ["--out-root", str(root), "--label", "scripted", "--task", task, "--mode", "team", "--agents", "2"]
    saved = _invoke([*base, "--scripted", str(replies)])
    assert "simulated-reply" not in saved and str(root) not in saved
    skip = [*base, "--skip-existing", "--scripted", str(alias)]
    for seat in reversed(seats):
        skip.extend(["--seat-model", f"{seat}=swarm:scripted"])
    assert _invoke([*skip, "--omp-overlay", str(root / "overlay.yml")]) == saved
    for change in (["--agents", "1"], ["--compact"], ["--scripted", "oracle"], ["--mode", "silent"],
                   ["--seat-model", f"{seats[0]}=codex:other"]):
        _invoke([*skip, *change], refuse=True)
    alias.write_text('["changed"]', encoding="utf-8")
    _invoke(skip, refuse=True)


def _history(path: Path, saved: str, skip: list[str]) -> None:
    record = json.loads(saved)
    legacy = {key: value for key, value in record.items() if key != "run_options_sha256"}
    other = {**record["seats"]["solo"], "harness": "codex"}
    for text in ("{", json.dumps(legacy), json.dumps(record | {"error": "timeout"}),
                 json.dumps(record | {"seats": {"solo": other}}), json.dumps(record | {"seats": {}}),
                 json.dumps(record | {"seat_models": {"solo": "another"}}), json.dumps(record | {"verifier_sha256": None})):
        path.write_text(text, encoding="utf-8")
        _invoke(skip, refuse=True)
        assert path.read_text(encoding="utf-8") == text
    path.unlink()
    _invoke(skip, refuse=True)
    assert not path.exists()


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _scenario(root, 26121701)
