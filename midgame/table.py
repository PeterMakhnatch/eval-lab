import sys
from collections import defaultdict
from pathlib import Path

from midgame.export import AS_IT_IS, job_runs, move_of, read_json, read_run, scan
from midgame.runs import dig, text_of
from midgame.settings import BATCH_SIGN_KEY, recorded_settings

UNKNOWN = "no readable config"
MEANS = ("replies", "input_tokens", "output_tokens")


def sign_of(folder: Path) -> str | None:
    home = folder.parent.parent
    known = recorded_settings(home / "supervisor-test") if folder.name.startswith("st-") else {}
    return known.get(BATCH_SIGN_KEY)


def row_of(folder: Path, sign: str | None = None) -> dict:
    config, bad, _ = read_json(folder / "config.json")
    if config is None:
        config = dig(read_json(folder / "result.json")[0], "config")
    place = text_of(dig(config, "task", "path"))
    state = UNKNOWN if place is None else Path(place).name
    move = AS_IT_IS if place is None else move_of(state, dig(config, "agent"))
    broken = bad or place is None
    return read_run(folder.parent.name, 1, folder, state, move, broken=broken, sign=sign).row


def rows_of(folder: Path) -> list[dict]:
    sign = sign_of(folder)
    path = folder.parent.parent / f"{folder.name}.json"
    job = read_json(path)[0]
    home = text_of(dig(job, "jobs_dir"))
    if home is not None and (Path(home) / str(dig(job, "job_name"))).resolve() == folder.resolve():
        return [run.row for run in job_runs(path, sign)]
    runs = [entry for entry in scan(folder) if entry.is_dir() and not entry.is_symlink()]
    if not runs:
        raise ValueError(f"{folder} has no runs")
    print(f"{folder.name}: no job file at {path}, absent runs are not counted", file=sys.stderr)
    return [row_of(entry, sign) for entry in runs]


def mean(rows: list[dict], key: str) -> float:
    known = [row[key] for row in rows if row[key] is not None]
    return sum(known) / max(1, len(known))


def main(jobs: list[str]) -> None:
    groups = defaultdict(list)
    for job in jobs:
        for row in rows_of(Path(job)):
            groups[row["state"], row["move"]].append(row)
    print(f"{'state':44} {'move':8} {'pass':>7} {'lost':>4} {'calls':>6} {'in':>9} {'out':>7}")
    for (state, move), rows in sorted(groups.items()):
        good = [row for row in rows if row["graded"]]
        passed, lost = sum(row["reward"] == 1 for row in good), len(rows) - len(good)
        calls, taken, given = (mean(good, key) for key in MEANS)
        print(
            f"{state:44} {move:8} {passed:>3}/{len(good):<3} {lost:>4} "
            f"{calls:6.1f} {taken:9.0f} {given:7.0f}"
        )


if __name__ == "__main__":
    main(sys.argv[1:])
