import json
import re
import shutil
from pathlib import Path

from midgame.harbor_agent import CHAT_FILE, RECORD_FILE, START_FILE

IMAGE_LINE = re.compile(r'^docker_image\s*=\s*".*"$', re.MULTILINE)


def write_point(trial: Path, task: Path, step: int, out: Path) -> Path:
    record = json.loads((trial / "agent" / RECORD_FILE).read_text())
    assert record["first_step"] == 0, "a decision point comes from a run with its full history"
    assert 1 <= step < len(record["calls"]), f"step {step} has no next call to compare with"
    taken = record["steps"][step - 1]
    assert taken["index"] == step and taken["image"], "the step has no snapshot"
    point = out / f"{task.name}-{trial.name.rsplit('__', 1)[-1].lower()}-s{step}"
    shutil.copytree(task, point)
    config, changed = IMAGE_LINE.subn(
        f'docker_image = "{taken["image"]}"', (task / "task.toml").read_text()
    )
    assert changed == 1, f"{task.name} needs exactly one docker_image line"
    (point / "task.toml").write_text(config)
    start = {
        "task": task.name,
        "trial": trial.name,
        "step": step,
        "session": record["session"],
        "message": record["calls"][step - 1]["message"],
        "next_input_tokens": record["calls"][step]["input_tokens"],
        "history": record["history"][: 2 * step + 1],
    }
    (point / "environment" / START_FILE).write_text(json.dumps(start, ensure_ascii=False, indent=1))
    shutil.copyfile(trial / "agent" / CHAT_FILE, point / "environment" / CHAT_FILE)
    return point
