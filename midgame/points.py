import json
import os
import re
import shutil
import tomllib
from pathlib import Path

from midgame.play import CHAT_FILE, RECORD_FILE, START_FILE

IMAGE_LINE = re.compile(r'^docker_image\s*=\s*".*"$', re.MULTILINE)
PLUGIN = "midgame.harbor_agent:MidgameAgent"
EXCLUDED_FILE = Path(__file__).with_name("excluded.txt")
EXCLUDED_MAX = 1000
OVERLAY = "bridge.yaml"
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
STATE_NAME = re.compile(r"(.+)-[a-z0-9]+-s[0-9]+")


class ExcludedTaskError(ValueError):
    pass


def excluded_tasks(path: Path) -> frozenset[str]:
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    names = [line for line in lines if line]
    assert len(names) <= EXCLUDED_MAX
    for name in names:
        if not TASK_ID.fullmatch(name):
            raise ValueError(f"{path.name}: {name!r} is not a task ID")
    return frozenset(name.lower() for name in names)


def refuse_excluded(folder: Path) -> None:
    names = {folder.name}
    state = STATE_NAME.fullmatch(folder.name)
    if state:
        names.add(state[1])
    config = folder / "task.toml"
    if config.exists():
        task = tomllib.loads(config.read_text(encoding="utf-8")).get("task") or {}
        names.add(str(task.get("name") or folder.name).rsplit("/", 1)[-1])
    found = sorted({name.lower() for name in names} & excluded_tasks(EXCLUDED_FILE))
    if found:
        raise ExcludedTaskError(f"{folder.name}: task {found[0]} is in {EXCLUDED_FILE.name}")


def write_whole(path: Path, text: str) -> None:
    fresh = path.with_name(f"{path.name}.new")
    path.parent.mkdir(parents=True, exist_ok=True)
    with fresh.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    fresh.replace(path)


def set_image(task: Path, state: Path, image: str) -> None:
    text = (task / "task.toml").read_text()
    config, changed = IMAGE_LINE.subn(f'docker_image = "{image}"', text)
    assert changed == 1, f"{task.name} needs exactly one docker_image line"
    (state / "task.toml").write_text(config)


def step_image(name: str, record: dict, step: int) -> str:
    if "kept_step" not in record:
        return record["steps"][0]["image"].rsplit("-", 1)[0] + f"-{step}"
    if record["image_problems"]:
        raise ValueError(f"{name}: its images are not in order: {record['image_problems'][0]}")
    if record["kept_step"] != step:
        raise ValueError(f"{name} kept only step {record['kept_step']}, not step {step}")
    return record["kept_image"]


def read_record(trial: Path) -> dict:
    return json.loads((trial / "agent" / RECORD_FILE).read_text(encoding="utf-8"))


def next_count(record: dict, step: int) -> tuple[int, str]:
    call = record["calls"][step]
    signs = call.get("signs")
    if not isinstance(signs, dict):
        return call["input_tokens"], ""
    stops, first = signs.get("stops"), signs.get("first_input_tokens")
    if signs.get("refused") or stops:
        return 0, "it had a safety stop"
    if type(first) is not int or first <= 0 or (stops is None and signs.get("requests") != 1):
        return 0, f"its first request is not known: {signs.get('requests_unknown') or 'no stops'}"
    return first, ""


def moment_problem(record: dict, step: int) -> str:
    asked = 1 <= step < len(record["calls"])
    why = next_count(record, step)[1] if asked else ""
    return f"the reply after step {step} gives no moment: {why}" if why else ""


def check_moment(trial: Path, task: Path, step: int, record: dict) -> str:
    refuse_excluded(task)
    assert record["first_step"] == 0, "a state comes from a run with its full history"
    assert 0 <= step <= len(record["steps"]), f"{trial.name} has no step {step}"
    image = step_image(trial.name, record, step)
    problem = moment_problem(record, step)
    if problem:
        raise ValueError(f"{trial.name}: {problem}")
    count = next_count(record, step)[0] if 1 <= step < len(record["calls"]) else 1
    if type(count) is not int or count <= 0:
        raise ValueError(f"{trial.name} has no input tokens for the request after step {step}")
    return image


def write_state(trial: Path, task: Path, step: int, out: Path, record: dict | None = None) -> Path:
    refuse_excluded(task)
    record = read_record(trial) if record is None else record
    image = check_moment(trial, task, step, record)
    state = out / f"{task.name}-{trial.name.rsplit('__', 1)[-1].lower()}-s{step}"
    shutil.copytree(task, state)
    set_image(task, state, image)
    start = {"step": step}
    if 1 <= step < len(record["calls"]):
        start |= {
            "session": record["session"],
            "message": record["calls"][step - 1]["message"],
            "next_input_tokens": next_count(record, step)[0],
            "history": record["history"][: 2 * step + 1],
        }
        shutil.copyfile(trial / "agent" / CHAT_FILE, state / "environment" / CHAT_FILE)
    if step < len(record["calls"]):
        (state / "environment" / START_FILE).write_text(json.dumps(start, ensure_ascii=False))
    return state


def write_origin(task: Path, out: Path) -> Path:
    refuse_excluded(task)
    state = out / f"{task.name}-origin-s0"
    shutil.copytree(task, state)
    (state / "environment" / START_FILE).write_text(json.dumps({"step": 0}))
    return state


def write_final(trial: Path, task: Path, out: Path, record: dict | None = None) -> Path:
    refuse_excluded(task)
    record = read_record(trial) if record is None else record
    if not record.get("final_image") or record["image_problems"]:
        raise ValueError(f"{trial.name} has no usable final image")
    state = out / f"{task.name}-{trial.name.rsplit('__', 1)[-1].lower()}-final"
    shutil.copytree(task, state)
    set_image(task, state, record["final_image"])
    return state


def move_agents(model: str, steps_max: int, moves: tuple[str, ...]) -> list[dict]:
    assert moves and set(moves) <= {"keep", "fresh"}
    return [
        {
            "import_path": PLUGIN,
            "model_name": model,
            "kwargs": {"steps_max": steps_max, "resume": move == "keep"},
        }
        for move in moves
    ]


def job_text(
    folder: Path, name: str, states: list[Path], agents: list[dict], *, runs: int, at_once: int
) -> str:
    assert states and agents and 1 <= runs <= 64 and 1 <= at_once <= 8
    for state in states:
        refuse_excluded(state)
    overlay = folder / OVERLAY
    job = {
        "schema_version": 2,
        "job_name": name,
        "jobs_dir": str(folder / "jobs"),
        "n_samples": runs,
        "n_concurrent_trials": at_once,
        "environment": {"type": "docker", "extra_docker_compose": [str(overlay)]},
        "agents": agents,
        "tasks": [{"path": str(state)} for state in states],
    }
    return json.dumps(job, indent=1)


def write_job(
    folder: Path, name: str, states: list[Path], agents: list[dict], *, runs: int, at_once: int
) -> Path:
    text = job_text(folder, name, states, agents, runs=runs, at_once=at_once)
    (folder / OVERLAY).write_text("services:\n  main:\n    network_mode: bridge\n")
    path = folder / f"{name}.json"
    write_whole(path, text)
    return path
