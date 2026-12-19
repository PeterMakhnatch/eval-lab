from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import os
import random
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from . import builder, cli, flight, harness

if TYPE_CHECKING:
    from . import runner


def _outcome(run: runner._Run) -> dict[str, Any]:
    from . import runner

    runner.docker_smoke._prepare(run.trial)
    overlay = json.loads((run.trial.host / "harbor-mounts.json").read_bytes())
    if run.trial.trial_subnet:
        networks = overlay["networks"]
        assert networks.keys() == {f"{seat}-world" for seat in run.seats}
        assert all(n["internal"] is True for n in networks.values())
        blocks = {ipaddress.IPv4Network(n["ipam"]["config"][0]["subnet"]) for n in networks.values()}
        pool = ipaddress.IPv4Network(run.trial.trial_subnet)
        assert len(blocks) == len(run.seats) and all(b.prefixlen == 28 and b.subnet_of(pool) for b in blocks)
    else:
        assert "networks" not in overlay
    if run.seat_clock:
        _exercise_writers(run)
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
        faults = [["--seat-clock"], ["--timeout", "31"], ["--mode", "sequential"], ["--seat-model", "codex:example"],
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
        _clock_options(args, saved)
        _subnets(args, saved, rng)


def _subnets(args: list[str], saved: str, rng: random.Random) -> None:
    from . import docker_smoke

    assert "trial_subnet" not in json.loads(saved)
    pools = ["192.168.255.0/24", "10.0.0.0/24", "172.31.0.0/24"]
    rng.shuffle(pools)
    for mode, pool in zip(("team", "silent", "solo"), pools, strict=True):
        case = [*args, "--label", f"net-{mode}", "--mode", mode, "--skip-existing"]
        enabled = [*case, "--trial-subnet", pool]
        receipt = _invoke(enabled)
        assert json.loads(receipt)["trial_subnet"] == pool and receipt == _invoke(enabled)
        _invoke(case, refuse=True)
        other = pools[(pools.index(pool) + 1) % 3]
        _invoke([*case, "--trial-subnet", other], refuse=True)
    invalid = ["0.0.0.0/24", "fd00::/24", "10.0.0.0/23", "172.32.0.0/24", "10.0.0.1/24", "10.0.0.0", "127.0.0.0/24"]
    rng.shuffle(invalid)
    for text in invalid:
        try:
            docker_smoke.trial_subnet(text)
        except ValueError:
            continue
        raise AssertionError(text)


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
                 json.dumps(record | {"seat_clock": flight.CLOCK_VERSION}), json.dumps(record | {"trial_subnet": "10.0.0.0/24"}),
                 json.dumps(record | {"seat_models": {"solo": "another"}}), json.dumps(record | {"verifier_sha256": None})):
        path.write_text(text, encoding="utf-8")
        _invoke(skip, refuse=True)
        assert path.read_text(encoding="utf-8") == text
    path.unlink()
    _invoke(skip, refuse=True)
    assert not path.exists()


def _clock_options(args: list[str], saved: str) -> None:
    baseline = json.loads(saved)
    assert "seat_clock" not in baseline
    case = [*args, "--skip-existing"]
    case[case.index("--label") + 1] = "clock"
    enabled = _invoke([*case, "--seat-clock"])
    assert _invoke([*case, "--seat-clock"]) == enabled
    _invoke(case, refuse=True)
    receipt = json.loads(enabled)
    assert receipt["seat_clock"] == flight.CLOCK_VERSION
    assert receipt["run_options_sha256"] != baseline["run_options_sha256"]
    assert flight.CLOCK_ENV not in enabled
    path = Path(case[case.index("--out-root") + 1]) / "clock" / "summary.json"
    receipt.pop("seat_clock")
    path.write_text(json.dumps(receipt), encoding="utf-8")
    _invoke([*case, "--seat-clock"], refuse=True)
    path.write_text(enabled, encoding="utf-8")


def _exercise_writers(original: runner._Run) -> None:
    from . import runner

    rng = random.Random(26121904)
    start = rng.randrange(10**13, 10**15)
    run = replace(original, env={flight.CLOCK_ENV: "stale"}, results={}, stem_seats={})
    seat_dir = run.root / "seat-cwds" / "solo"
    wrapper = runner._write_seat_wrapper(run.trial, "solo", seat_dir)
    instruction = (run.trial.task_dir / "instructions" / "solo.md").read_text(encoding="utf-8")
    prompt = runner._build_prompt("solo", "solo", wrapper, instruction, run.extra, "example")
    envs = []
    with patch.object(runner, "_spawn", return_value=(0, False)) as spawn:
        for i, stem in enumerate(("solo", "pass2", "reviewer", "falsifier", "off")):
            run.seat_clock = stem != "off"
            readonly = stem in ("reviewer", "falsifier")
            clock = SimpleNamespace(monotonic_ns=lambda i=i: start + i * 90 * flight.SECOND)
            with patch.object(flight, "time", clock):
                runner._run_seat(run, stem, "example", seat_dir, prompt, 600, read_only=readonly)
            _, argv, _, _, _, budget, env = spawn.call_args.args
            assert budget == 600 and env["RS_STEM"] == stem and env["RS_HARNESS"] == "omp"
            assert argv[-1].endswith(prompt) and run.env == {flight.CLOCK_ENV: "stale"}
            if i < 2:
                assert "600 s time limit" in argv[-1] and "last 150 s" in argv[-1]
                assert flight.CLOCK_ENV in env
                envs.append(env)
            else:
                assert argv[-1] == prompt and flight.CLOCK_ENV not in env
    assert envs[0][flight.CLOCK_ENV] != envs[1][flight.CLOCK_ENV]
    _clock_steps(run.root / "bridge.jsonl", envs, start, rng)


def _clock_steps(log: Path, envs: list[dict[str, str]], start: int, rng: random.Random) -> None:
    steps = [(0, 299, ""), (0, 300, "about 300 s"), (1, 300, ""), (1, 390, "about 300 s"),
             (0, 450, "about 150 s"), (1, 521, "about 169 s"), (0, 601, "less than 1 s")]
    for i, (seat, t, expected) in enumerate(steps):
        clock = SimpleNamespace(monotonic_ns=lambda t=t: start + t * flight.SECOND, time=lambda t=t: float(1000 - t))
        stdout, stderr = io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO())
        with (
            patch.dict(os.environ, envs[seat], clear=True),
            patch.object(flight, "time", clock),
            patch.object(flight.secrets, "token_hex", return_value=f"{rng.getrandbits(48):012x}"),
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
        ):
            cmd = "if env | grep -q '^RS_WRITER_CLOCK_NS='; then exit 97; fi; printf result; printf err >&2; exit 7"
            assert flight.record(log, "solo", ["sh"], [cmd]) == 7
        assert stdout.seek(0) == stderr.seek(0) == 0 and stdout.read() == "result"
        assert stderr.read() == ("err\nWriter clock estimates " + expected + " left for this call.\n" if expected else "err")
        rows = flight.read(log)
        assert len(rows) == 2 * (i + 1)
        assert all(v["tail"] == "resulterr" and v["rc"] == 7 for v in rows if v["ev"] == "cmd_end")
    for value in ("", "wrong", "1:0", "1:999999999999999", "1:" + "7" * 99, "1:３"):
        assert flight._clock_notice(value) == ""


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _scenario(root, 26121701)
