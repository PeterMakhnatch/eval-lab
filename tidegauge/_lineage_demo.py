from __future__ import annotations

import json
from pathlib import Path

from tidegauge import _audit_demo
from tidegauge.atif_v2 import NATIVE


def example(name: str, copied: bool) -> list[dict]:
    assert name in ("builder", "reviewer")
    send = name == "builder"
    kind = "message_send" if send else "message_read"
    send_data = {"message_id": "change-12", "recipients": [{"trajectory_id": "reviewer"}]}
    read_data = {"message_ids": ["change-12"], "senders": [{"trajectory_id": "builder"}]}
    action = {"action_id": "a1", "name": kind, "type": "tool", "errored": False,
              "canonical": {"type": kind, kind: {"channel_id": "review", **(send_data if send else read_data)}}}
    step = dict(step_id=1, source="agent", actions=[action], content=[dict(type="action", action_id="a1")],
                metrics={"input_tokens": 150, "output_tokens": 18})
    if copied:
        step.update(original_trajectory_id="previous-review", original_trajectory_reason="continuation")
    trace = dict(agent={"name": name}, status="cancelled" if copied else "completed", step_count=1)
    return [
        dict(type="meta", meta={"schema_version": "ATIF-v2.0", "document_type": "trajectories"}),
        dict(type="trajectory", trajectory_id=name, trajectory=trace),
        dict(type="step", trajectory_id=name, step=step),
    ]


def write(root: Path) -> None:
    _audit_demo.write_pair(root)
    for arm in ("control", "interrupted"):
        for name in ("builder", "reviewer"):
            folder = root / arm / "patch-review__001" / "seats" / name / "agent"
            folder.mkdir(parents=True)
            rows = example(name, arm == "interrupted" and name == "reviewer")
            with (folder / NATIVE).open("x", encoding="utf-8") as f:
                for row in rows:
                    print(json.dumps(row, sort_keys=True), file=f)
