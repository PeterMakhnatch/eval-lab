from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import builder, docker_smoke, flight, harness, replay_prepare, spec, verifier_archive
from .rt_common import canon, sha256_text

MAX_INPUT_BYTES = 4 << 20
REFUSAL = "--skip-existing cannot verify this saved run against the requested settings. Use a new --label to start a new trial."


@dataclass(frozen=True)
class Options:
    expected: dict[str, str]
    models: dict[str, tuple[str, str]]
    overlay: Path | None
    scripted: str | None
    archive: verifier_archive.Plan | None = None


def add_protocol_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--verifier-archive", type=Path, help="save exact grader inputs in a dedicated private directory outside the repository and runs")
    parser.add_argument("--skip-existing", action="store_true", help="reuse only a completed run with matching settings. Give changed or unverifiable runs a new --label")
    parser.add_argument("--trial-subnet", type=docker_smoke.trial_subnet, metavar="PRIVATE_IPV4/24",
                        help="reserve a separate unused RFC 1918 /24 per concurrent trial and split it into internal /28 seat networks")
    parser.add_argument("--seat-clock", action="store_true", help="tell writers their time budget and show time left after bridge commands in the second half")
    parser.add_argument("--extra-prompt", default="", help="text appended to every seat's prompt")


def _snapshot(path: Path, target: Path, option: str) -> str:
    try:
        if not path.is_file() or path.stat().st_size > MAX_INPUT_BYTES:
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError
        with target.open("xb") as stream:
            target.chmod(0o600)
            stream.write(data)
    except (OSError, ValueError):
        raise ValueError(f"Cannot read {option} as a regular file of at most {MAX_INPUT_BYTES} bytes. Check the input and --label.") from None
    return hashlib.sha256(data).hexdigest()


def prepare(args: argparse.Namespace, content: spec.TaskContent, base: str, seat_models: dict[str, str],
            root: Path, task_dir: Path) -> Options:
    assert 0 < len(seat_models) <= 10 and task_dir.is_dir()
    models = {role: harness.split_spec(text) for role, text in seat_models.items()}
    names = {name for name, _ in models.values()}
    expected = {"task": content.name, "mode": base, "orchestration_mode": args.mode}
    archive = None
    if args.verifier_archive is None:
        expected["verifier_sha256"] = builder.staged_verifier_sha256(task_dir / "tests")
    else:
        expected["verifier_sha256"] = replay_prepare._verifier(content, base)
        inputs = tuple(Path(name) for name in (args.db, args.omp_overlay, args.scripted) if name)
        archive = verifier_archive.prepare(args.verifier_archive, task_dir / "tests", expected,
                                           (root, Path(args.out_root), *inputs))
        expected["verifier_archive_sha256"] = archive.anchor.verifier_archive_sha256
    if args.seat_clock:
        expected["seat_clock"] = flight.CLOCK_VERSION
    if args.trial_subnet:
        expected["trial_subnet"] = args.trial_subnet
    request: dict[str, Any] = {
        **expected, "schema": 1, "task_tree": builder.tree_digest(task_dir), "assignments": models,
        "extra_prompt": sha256_text(args.extra_prompt), "timeout": args.timeout, "scrub_env": not args.no_scrub_env,
    }
    modules = ["runner.py", "harness.py"]
    if args.trial_subnet:
        modules.append("docker_smoke.py")
    if args.seat_clock:
        modules.append("flight.py")
    if args.mode in ("falsify-loop", "team-falsify"):
        modules.append("falsify_loop.py")
    request["protocol"] = {name: sha256_text(Path(__file__).with_name(name).read_text(encoding="utf-8")) for name in modules}
    overlay = scripted = None
    if "omp" in names and args.omp_overlay and Path(args.omp_overlay).is_file():
        source = Path(args.omp_overlay)
        overlay = root / ("overlay" + source.suffix)
        request["overlay"] = _snapshot(source, overlay, "--omp-overlay")
    if "swarm" in names:
        request.update(agents=args.agents, compact=args.compact)
    if ("swarm", "scripted") in models.values() and args.scripted:
        if args.scripted in harness.SCRIPTS:
            request["builtin"] = scripted = args.scripted
            if scripted == "mixed":
                request["alternative"] = sha256_text(canon(content.alt_gold_files))
        else:
            target = root / "scripted.json"
            request["replies"] = _snapshot(Path(args.scripted), target, "--scripted")
            scripted = str(target)
    expected["run_options_sha256"] = sha256_text(canon(request))
    return Options(expected, models, overlay, scripted, archive)


def _recorded_seats(seats: Any, options: Options) -> bool:
    mode = options.expected["orchestration_mode"]
    required = set(options.models)
    if mode in ("sequential", "review-loop", "falsify-loop"):
        required.discard("solo")
    if not isinstance(seats, dict) or not required <= seats.keys() or len(seats) > 2 * len(options.models):
        return False
    for stem, record in seats.items():
        role = stem.removesuffix("_pass2") if mode == "team-falsify" else stem
        if stem == "pass2" and mode in ("review-loop", "falsify-loop"):
            role = "writer"
        if role not in required or not isinstance(record, dict) or not isinstance(record.get("model"), str):
            return False
        name, model = harness.split_spec(record["model"])
        if record.get("harness") != name or (name, model) != options.models[role]:
            return False
    return True


def _matches(saved: Any, options: Options, label: str) -> bool:
    if not isinstance(saved, dict) or saved.get("label") != label or saved.get("error", True) is not None:
        return False
    reward = saved.get("reward")
    if saved.get("verifier_error") is not False or type(reward) not in (float, int) or reward not in (0, 1):
        return False
    if any(saved.get(key) != value for key, value in options.expected.items()):
        return False
    if any(name in saved and name not in options.expected for name in ("seat_clock", "trial_subnet")):
        return False
    roster = saved.get("seat_models")
    if not isinstance(roster, dict) or roster.keys() != options.models.keys():
        return False
    for role, model in options.models.items():
        if not isinstance(roster[role], str) or harness.split_spec(roster[role]) != model:
            return False
    return _recorded_seats(saved.get("seats"), options)


def print_existing(out_dir: Path, options: Options) -> bool:
    try:
        out_dir.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise ValueError(REFUSAL) from None
    try:
        if out_dir.is_symlink():
            raise ValueError
        data = replay_prepare._bounded_read(out_dir / "summary.json", replay_prepare.LIMITS["summary.json"])
        text = data.decode("utf-8")
        saved = json.loads(text, object_pairs_hook=replay_prepare.unique_fields)
        if not _matches(saved, options, out_dir.name):
            raise ValueError
        if options.archive:
            verifier_archive.require_existing(options.archive)
    except (OSError, ValueError, RecursionError, AssertionError):
        raise ValueError(REFUSAL) from None
    print(text.rstrip("\n"), flush=True)
    return True
