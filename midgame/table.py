import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Run:
    state: str
    move: str
    reward: float | None
    problem: str
    calls: int
    input_tokens: int
    output_tokens: int


def read_run(path: Path) -> Run:
    result = json.loads(path.read_text())
    state = Path(result["config"]["task"]["path"]).name
    agent = result["config"]["agent"]
    move = "keep" if agent["kwargs"].get("resume") else "clear"
    if state.endswith("-s0"):
        move = "restart"
    if agent["name"] == "nop":
        move = "as it is"
    problem = str((result.get("exception_info") or {}).get("exception_type") or "")
    rewards = (result.get("verifier_result") or {}).get("rewards") or {}
    reward = rewards.get("reward")
    measured = reward is not None and problem in ("", "AgentTimeoutError")
    used = result.get("agent_result") or {}
    return Run(
        state,
        move,
        float(reward) if measured else None,
        problem,
        int((used.get("metadata") or {}).get("calls") or 0),
        int(used.get("n_input_tokens") or 0),
        int(used.get("n_output_tokens") or 0),
    )


def main(jobs: list[str]) -> None:
    groups = defaultdict(list)
    for job in jobs:
        for path in sorted(Path(job).glob("*/result.json")):
            run = read_run(path)
            groups[run.state, run.move].append(run)
    print(f"{'state':44} {'move':8} {'pass':>7} {'lost':>4} {'calls':>6} {'in':>9} {'out':>7}")
    for (state, move), runs in sorted(groups.items()):
        good = [run for run in runs if run.reward is not None]
        passed = sum(run.reward == 1 for run in good)
        count = max(1, len(good))
        means = [
            sum(getattr(run, key) for run in good) / count
            for key in ("calls", "input_tokens", "output_tokens")
        ]
        print(
            f"{state:44} {move:8} {passed:>3}/{len(good):<3} {len(runs) - len(good):>4} {means[0]:6.1f} {means[1]:9.0f} {means[2]:7.0f}"
        )


if __name__ == "__main__":
    main(sys.argv[1:])
