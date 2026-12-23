import json
import re
import shutil
from pathlib import Path

from midgame.play import CHAT_FILE, RECORD_FILE, START_FILE

IMAGE_LINE = re.compile(r'^docker_image\s*=\s*".*"$', re.MULTILINE)
PLUGIN = "midgame.harbor_agent:MidgameAgent"


def write_state(trial: Path, task: Path, step: int, out: Path) -> Path:
    record = json.loads((trial / "agent" / RECORD_FILE).read_text())
    assert record["first_step"] == 0, "a state comes from a run with its full history"
    assert 0 <= step <= len(record["steps"]), f"{trial.name} has no step {step}"
    image = record["steps"][0]["image"].rsplit("-", 1)[0] + f"-{step}"
    state = out / f"{task.name}-{trial.name.rsplit('__', 1)[-1].lower()}-s{step}"
    shutil.copytree(task, state)
    text = (task / "task.toml").read_text()
    config, changed = IMAGE_LINE.subn(f'docker_image = "{image}"', text)
    assert changed == 1, f"{task.name} needs exactly one docker_image line"
    (state / "task.toml").write_text(config)
    start = {"step": step}
    if 1 <= step < len(record["calls"]):
        start |= {
            "session": record["session"],
            "message": record["calls"][step - 1]["message"],
            "next_input_tokens": record["calls"][step]["input_tokens"],
            "history": record["history"][: 2 * step + 1],
        }
        shutil.copyfile(trial / "agent" / CHAT_FILE, state / "environment" / CHAT_FILE)
    if step < len(record["calls"]):
        (state / "environment" / START_FILE).write_text(json.dumps(start, ensure_ascii=False))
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


def write_job(
    folder: Path, name: str, states: list[Path], agents: list[dict], *, runs: int, at_once: int
) -> Path:
    assert states and agents and 1 <= runs <= 64 and 1 <= at_once <= 8
    overlay = folder / "bridge.yaml"
    overlay.write_text("services:\n  main:\n    network_mode: bridge\n")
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
    path = folder / f"{name}.json"
    path.write_text(json.dumps(job, indent=1))
    return path
