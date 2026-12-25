import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from mixswarm import nd_net, nd_places
from mixswarm.nd_places import Places

BLOCKS_FROM, NUDGE_FROM, TAGS_FROM, TOLD_FROM, KIND_FROM = 6, 7, 8, 9, 11
NUDGE_KINDS = ("told", "demand", "claim")
MODELS = {
    "H": "claude-haiku-5-5",
    "S": "claude-sonnet-5-6",
    "O": "claude-opus-5-6",
    "G": "grade",
}
SEATS_MAX = 8
STEPS_MAX = 200
QUOTA_LIMIT = 0.78
HARBOR_SECONDS = 6 * 3600
LANE_OUTPUT = 1
HERE = Path(__file__).resolve().parent
LAUNCHER, NETWORK = HERE / "nd_launch.py", HERE / "nd_net.yaml"
AGENT, GRADER = "mixswarm.harbor_agent:SwarmAgent", "mixswarm.nd_grade:GradeSwarm"
RECORD, EVALUATION = "agent/swarm-record.json", "verifier/eval.json"
ENDED, JOB, STARTS = "RUN ENDED:", "job ", " starts"
TIMED_OUT = 124
CHAT_KEYS = ("seat", "model", "ending", "calls", "tokens", "error")
CHAT_KEYS_NEW = ("extra_blocks", "commands_run", "completes", "models_seen")


class RunError(Exception):
    pass


def need(fact: object, text: str) -> None:
    if not fact:
        raise RunError(text)


def models_of(letters: str) -> list[str]:
    fits = 0 < len(letters) <= SEATS_MAX and set(letters) <= set(MODELS)
    need(fits, f"seats need 1 to {SEATS_MAX} letters of {sorted(MODELS)}")
    need("G" not in letters or letters == "G", "a grade run has 1 grade seat")
    return [MODELS[letter] for letter in letters]


def is_plain(options: argparse.Namespace) -> bool:
    return options.nudge == 0 and options.snapshots == "off" and options.start_patch is None


def tells_extra_blocks(plugin: Path) -> bool:
    return "extra_blocks" in (plugin / "mixswarm" / "harbor_agent.py").read_text()


def check_plugin(options: argparse.Namespace, places: Places) -> None:
    number = int(options.plugin[1:])
    tells = tells_extra_blocks(places.plugin(options.plugin)) or options.extra_blocks == "silent"
    need(tells, "this plugin has no extra_blocks: give --extra-blocks silent")
    need(number >= BLOCKS_FROM or options.blocks == 1, "this plugin runs 1 block: give --blocks 1")
    need(number >= NUDGE_FROM or is_plain(options), "this plugin has no nudge or start_patch")
    old = options.strip_tags == "off" and options.teammates is None
    need(number >= TAGS_FROM or old, "this plugin has no strip_tags or teammates")
    untold = options.nudge_told == 0 and options.earlier == "hidden"
    need(number >= TOLD_FROM or untold, "this plugin has no nudge_told or earlier")
    told = options.nudge_kind == NUDGE_KINDS[0]
    need(number >= KIND_FROM or told, "this plugin has no nudge_kind")


def check(options: argparse.Namespace, places: Places) -> None:
    models_of(options.seats)
    need(1 <= options.relay <= 8 and 1 <= options.steps_max <= STEPS_MAX, "relay or steps_max")
    need(1 <= options.blocks <= 8 and 0 <= options.nudge <= 5, "blocks or nudge")
    check_plugin(options, places)
    patch = options.start_patch
    need(options.nudge == 0 or options.snapshots == "on", "a nudge needs --snapshots on")
    need(patch is None or patch.is_file(), "no such patch file")
    need(options.seats != "G" or patch is not None, "a grade run needs --start-patch")
    alone = options.queue == "on" and options.teammates == "hidden"
    need(not alone, "the queue tells the seats about the team")
    need(0 <= options.nudge_told <= options.nudge, "nudge_told is at most nudge")
    kind = options.nudge_kind
    need(kind == NUDGE_KINDS[0] or options.nudge_told > 0, f"nudge_kind {kind} needs nudge_told")
    need(options.earlier == "hidden" or patch is not None, "earlier told needs --start-patch")
    if options.seats != "G":
        seen = options.quota_seen
        need(seen is not None and 0 <= seen < QUOTA_LIMIT, f"--quota-seen below {QUOTA_LIMIT}")


def agent_options(options: argparse.Namespace, plugin: Path) -> dict[str, str]:
    number = int(options.plugin[1:])
    found = {"seats": ",".join(models_of(options.seats)), "queue": options.queue}
    found |= {"steps_max": str(options.steps_max), "budget": options.budget}
    found |= {"relay": str(options.relay), "reply_seconds": str(options.reply_seconds)}
    if tells_extra_blocks(plugin):
        found["extra_blocks"] = options.extra_blocks
    if number >= BLOCKS_FROM:
        found["blocks"] = str(options.blocks)
    if number >= NUDGE_FROM:
        found |= {"nudge": str(options.nudge), "snapshots": options.snapshots}
        if options.start_patch:
            found["start_patch"] = str(options.start_patch)
    if number >= TAGS_FROM:
        found["strip_tags"] = options.strip_tags
        if options.teammates:
            found["teammates"] = options.teammates
    if options.nudge_told:
        found["nudge_told"] = str(options.nudge_told)
    if options.nudge_kind != NUDGE_KINDS[0]:
        found["nudge_kind"] = options.nudge_kind
    if options.earlier == "told":
        found["earlier"] = "told"
    return found


def job_config(job: str, options: argparse.Namespace, places: Places) -> dict:
    agent = {
        "import_path": GRADER if options.seats == "G" else AGENT,
        "kwargs": agent_options(options, places.plugin(options.plugin)),
    }
    environment = {
        "type": "docker",
        "override_cpus": 4,
        "override_memory_mb": 8192,
        "override_storage_mb": 20480,
        "suppress_override_warnings": True,
        "extra_docker_compose": [str(NETWORK)],
    }
    return {
        "schema_version": 2,
        "job_name": job,
        "jobs_dir": str(places.jobs),
        "n_samples": 1,
        "n_concurrent_trials": 1,
        "environment": environment,
        "agents": [agent],
        "tasks": [{"path": str(places.tasks / f"{places.task_prefix}{options.task}")}],
    }


def shape_of(options: argparse.Namespace) -> str:
    shape = f"{options.seats}-q{options.queue}-x{options.relay}-b{options.budget[0]}"
    shape += f"-e{options.extra_blocks[0]}-m{options.blocks}"
    if not is_plain(options):
        told = f"t{options.nudge_told}" if options.nudge_told else ""
        told += "" if options.nudge_kind == NUDGE_KINDS[0] else options.nudge_kind[0]
        shape += f"-g{options.nudge}{told}-k{options.snapshots[1]}"
    if options.start_patch:
        mark = hashlib.sha256(options.start_patch.read_bytes()).hexdigest()
        shape += f"-p{mark[:8]}"
    shape += "-z" if options.strip_tags == "on" else ""
    shape += "-y" if options.earlier == "told" else ""
    return shape + (f"-w{options.teammates[0]}" if options.teammates else "")


def harbor(command: list[str], log: Path, values: dict[str, str]) -> int:
    lane_lock = os.dup(LANE_OUTPUT)
    try:
        with open(log, "wb") as sink:
            done = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                env=values,
                pass_fds=(lane_lock,),
                timeout=HARBOR_SECONDS,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return TIMED_OUT
    finally:
        os.close(lane_lock)
    return done.returncode


def is_there(path: Path) -> bool:
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def finished_trials(folder: Path) -> list[Path]:
    if not is_there(folder):
        return []
    trials = [folder / name for name in sorted(os.listdir(folder))]
    return [trial for trial in trials if is_there(trial / "result.json")]


def is_paid(trial: Path) -> bool:
    return is_there(trial / RECORD) or is_there(trial / EVALUATION)


def paid_trials(folder: Path) -> list[Path]:
    names = sorted(os.listdir(folder)) if is_there(folder) else []
    return [folder / name for name in names if is_paid(folder / name)]


def run_job(job: str, path: Path, plugin: Path, places: Places) -> Path:
    assert NETWORK.is_file() and LAUNCHER.is_file() and path.is_file()
    values = {**os.environ, "TMPDIR": str(places.tmp), "PYTHONPATH": str(plugin)}
    values["PYTHONDONTWRITEBYTECODE"] = "1"
    if places.path_first:
        values["PATH"] = f"{places.path_first}:{values.get('PATH', os.defpath)}"
    command = [str(places.python), "-B", "-P", str(LAUNCHER), "run", "-c", str(path)]
    with nd_net.slot(places.tmp / "net-slots") as (agent_subnet, verifier_subnet):
        values |= {"MIXSWARM_SUBNET": agent_subnet, "MIXSWARM_SUBNET_V": verifier_subnet}
        code = harbor(command, path.with_suffix(".log"), values)
    trials = finished_trials(places.jobs / job)
    need(len(trials) == 1, f"{job}: {len(trials)} trials, Harbor exit {code}")
    return trials[0]


def chat_of(seat: dict) -> dict:
    chat = {key: seat[key] for key in CHAT_KEYS} | {key: seat.get(key) for key in CHAT_KEYS_NEW}
    chat |= {key: len(seat.get(key) or []) for key in ("resumes", "empty_replies")}
    return chat | {"commands": len(seat["steps"])}


def evaluation_of(trial: Path) -> dict | None:
    path = trial / EVALUATION
    if not is_there(path):
        return None
    verdict = json.loads(path.read_text())
    return {key: verdict.get(key) for key in ("error", "agent_patch_applied")}


def exception_of(result: dict) -> str | None:
    found = result.get("exception_info")
    if found is None:
        return None
    return found.get("exception_message") or found.get("exception_type") or "no message"


def look(trial: Path) -> dict:
    result = json.loads((trial / "result.json").read_text())
    reward_file, record_file = trial / "verifier" / "reward.json", trial / RECORD
    reward = json.loads(reward_file.read_text()) if is_there(reward_file) else None
    row = {"trial": str(trial), "exception": exception_of(result), "reward": reward}
    row |= {"chats": [], "failed_seats": None, "evaluation": evaluation_of(trial)}
    if not is_there(record_file):
        return row
    record = json.loads(record_file.read_text())
    row |= {key: record[key] for key in ("failed_seats", "queue", "options")}
    row |= {"quota": record["quota_used"], "checkout": record["checkout"].get("saved")}
    return row | {"chats": [chat_of(seat) for seat in record["seats"]]}


def ended_line(shape: str, options: argparse.Namespace, row: dict) -> str:
    reward = row["reward"] or {}
    return (
        f"{ENDED} {shape} {options.task} s{options.steps_max}"
        f" resolved {reward.get('n_resolved')} of {reward.get('n_subtasks')},"
        f" visible_ok {reward.get('visible_ok')}, regressions {reward.get('n_regressions')},"
        f" grader_failed {reward.get('grader_failed')}, exception {row['exception']},"
        f" failed seats {row['failed_seats']}"
    ).replace("\n", " ")


def purchase_mark() -> str:
    return f"u{secrets.token_hex(4)}"


def job_name(shape: str, options: argparse.Namespace, now: datetime, mark: str) -> str:
    end = f"s{options.steps_max}-n{options.run}-{now:%m%dT%H%M%S}"
    return f"{shape}-{mark}-{options.task}-{end}"


def claim_job(job: str, config: dict, places: Places) -> Path:
    need(not is_there(places.jobs / job), f"the job {job} is there already")
    path = places.tmp / f"{job}.json"
    with open(path, "x") as out:
        json.dump(config, out, indent=1)
    return path


def parser_of() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mixswarm.nd_run")
    parser.add_argument("seats", help="1 letter a seat: H Haiku, S Sonnet, O Opus; G grades")
    nd_places.add_options(parser)
    parser.add_argument("--plugin", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--run", type=int, default=1)
    parser.add_argument("--queue", choices=("on", "off"), default="on")
    parser.add_argument("--relay", type=int, default=1)
    parser.add_argument("--budget", choices=("told", "hidden"), default="told")
    parser.add_argument("--steps-max", type=int, default=60)
    parser.add_argument("--reply-seconds", type=int, default=300)
    parser.add_argument("--extra-blocks", choices=("told", "silent"), default="told")
    parser.add_argument("--blocks", type=int, default=5)
    parser.add_argument("--nudge", type=int, default=0)
    parser.add_argument("--nudge-told", type=int, default=0)
    parser.add_argument("--nudge-kind", choices=NUDGE_KINDS, default=NUDGE_KINDS[0])
    parser.add_argument("--snapshots", choices=("on", "off"), default="off")
    parser.add_argument("--start-patch", type=Path)
    parser.add_argument("--earlier", choices=("told", "hidden"), default="hidden")
    parser.add_argument("--strip-tags", choices=("on", "off"), default="off")
    parser.add_argument("--teammates", choices=("told", "hidden"))
    parser.add_argument("--quota-seen", type=float)
    return parser


def main(argv: list[str]) -> int:
    options = parser_of().parse_args(argv)
    places = nd_places.read(options)
    try:
        check(options, places)
        for folder in (places.jobs, places.tmp):
            folder.mkdir(exist_ok=True)
        shape = shape_of(options)
        job = job_name(shape, options, datetime.now(UTC), purchase_mark())
        path = claim_job(job, job_config(job, options, places), places)
        print(f"{JOB}{job}{STARTS}", flush=True)
        row = look(run_job(job, path, places.plugin(options.plugin), places))
    except (
        RunError,
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        print(f"RUN FAILED: {type(error).__name__}: {error}")
        return 1
    print(json.dumps(row, indent=1))
    print(ended_line(shape, options, row))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
