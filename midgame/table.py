import argparse
import os
import sys
from collections import defaultdict
from pathlib import Path

from midgame.disk import DiskRule, list_of, rule_of
from midgame.export import AS_IT_IS, checks_first, job_runs, move_of, read_json, read_run, scan
from midgame.runs import dig, text_of
from midgame.settings import BATCH_SIGN_KEY, RECORD_FILE, recorded_settings

UNKNOWN = "no readable config"
UNAVAILABLE = "unavailable"
MEANS = {"replies": 1, "input_tokens": 0, "output_tokens": 0}


def sign_of(folder: Path) -> str | None:
    work = folder.parent.parent / "supervisor-test"
    if not folder.name.startswith("st-"):
        return None
    if not (work / RECORD_FILE).exists():
        text = f"{folder.name}: no {RECORD_FILE} in {work}, so the {BATCH_SIGN_KEY} is not known"
        print(f"{text}: a run counts without the start of the verifier", file=sys.stderr)
    return recorded_settings(work).get(BATCH_SIGN_KEY)


def row_of(folder: Path, sign: str | None = None, rule: DiskRule | None = None) -> dict:
    config, bad, _ = read_json(folder / "config.json")
    if config is None:
        config = dig(read_json(folder / "result.json")[0], "config")
    place = text_of(dig(config, "task", "path"))
    state = UNKNOWN if place is None else Path(place).name
    move = AS_IT_IS if place is None else move_of(state, dig(config, "agent"))
    broken = bad or place is None
    checked, name = checks_first(dig(config, "agent")), folder.parent.name
    given = {"broken": broken, "sign": sign, "checked": checked, "rule": rule}
    return read_run(name, 1, folder, state, move, **given).row


def folder_of(given: Path) -> Path:
    plain = Path(os.path.abspath(given))
    has_job = (plain.parent.parent / f"{plain.name}.json").exists()
    return plain if has_job else plain.resolve()


def rows_of(given: Path, experiment: Path | None = None) -> list[dict]:
    folder = folder_of(given)
    home = folder.parent.parent
    listing = list_of(home, experiment)
    sign, rule = sign_of(folder), rule_of(home, folder.name, listing)
    if folder.name.startswith("st-") and listing.parent != experiment:
        text = f"{folder.name}: the rule for a full disk is that of {listing}"
        print(f"{text}, --experiment FOLDER gives that of the test", file=sys.stderr)
    path = folder.parent.parent / f"{folder.name}.json"
    job = read_json(path)[0]
    jobs = text_of(dig(job, "jobs_dir"))
    if jobs is not None and (Path(jobs) / str(dig(job, "job_name"))).resolve() == folder.resolve():
        return [run.row for run in job_runs(path, sign, rule)]
    runs = [entry for entry in scan(folder) if entry.is_dir() and not entry.is_symlink()]
    if not runs:
        raise ValueError(f"{folder} has no runs")
    print(f"{folder.name}: no job file at {path}, absent runs are not counted", file=sys.stderr)
    return [row_of(entry, sign, rule) for entry in runs]


def mean(rows: list[dict], key: str) -> str:
    known = [row[key] for row in rows if row[key] is not None]
    return f"{sum(known) / len(known):.{MEANS[key]}f}" if known else UNAVAILABLE


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m midgame.table", allow_abbrev=False)
    parser.add_argument("jobs", nargs="*", type=Path, help="job folders")
    parser.add_argument("--experiment", type=Path, help="folder of the test with allowlist.json")
    options = parser.parse_args(argv)
    groups = defaultdict(list)
    for job in options.jobs:
        for row in rows_of(job, options.experiment):
            groups[row["state"], row["move"]].append(row)
    print(f"{'state':44} {'move':8} {'pass':>7} {'lost':>4} {'calls':>6} {'in':>9} {'out':>7}")
    for (state, move), rows in sorted(groups.items()):
        good = [row for row in rows if row["graded"]]
        passed, lost = sum(row["reward"] == 1 for row in good), len(rows) - len(good)
        calls, taken, given = (mean(good, key) for key in MEANS)
        print(
            f"{state:44} {move:8} {passed:>3}/{len(good):<3} {lost:>4} "
            f"{calls:>6} {taken:>9} {given:>7}"
        )


if __name__ == "__main__":
    main(sys.argv[1:])
