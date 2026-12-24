import contextlib
import io
import json
import random
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from midgame import driver, export
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import FOREIGN, PLAN, SECRETS, Harbor
from midgame._sim_report import Require, check_all_left, check_no_tasks, check_report
from midgame.play import RECORD_FILE, START_FILE

CASES = {
    *("fail_reads again", "fail_reads draw", "fail_reads export", "interrupt_draw"),
    *("retry pool", "retry a", "retry b", "check_gate_states", "check_first_count"),
    "refresh_export",
}


def break_record(lab: Harbor, path: Path) -> None:
    rows = [row for row in export.job_rows(path) if row["graded"]]
    if rows:
        lab.broken = rows[-1]["trial"]
        record = lab.home / "jobs" / path.stem / lab.broken / "agent" / RECORD_FILE
        record.write_bytes(record.read_bytes().replace(b"text 0", b"text \xff", 1))
        lab.cut.add(lab.broken)
        (row,) = (row for row in lab.truth if row.get("trial") == lab.broken)
        row |= {"reason": "missing", "reward": None}


def files_of(lab: Harbor) -> dict[Path, bytes]:
    folders = [lab.home, lab.home / "supervisor-test"]
    paths = [path for folder in folders if folder.is_dir() for path in folder.iterdir()]
    return {path: path.read_bytes() for path in paths if path.is_file()}


def fail_reads(lab: Harbor, job: str, words: tuple[str, ...], require: Require) -> None:
    trials = sorted((lab.home / "jobs" / job).glob("*/result.json"))
    before, real = files_of(lab), Path.read_bytes
    for part in ("config.json", "result.json", f"agent/{RECORD_FILE}", "verifier/test-stdout.txt"):
        target = trials[0].parent / part

        def failing(path: Path, target: Path = target) -> bytes:
            if path == target:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with patched((Path, "read_bytes", failing)):
            lab.refuse(target.name, *words)
    require("a_failed_read_writes_nothing", files_of(lab) == before)
    lab.done.add(f"fail_reads {words[0]}")


def write_retries(lab: Harbor, kind: str, lost: bool, require: Require) -> list[Path]:
    name, task = f"st-{kind}", kind.removeprefix("pool-")
    ended = lab.home / "jobs" / name / "result.json"
    saved = ended.read_text()
    ended.unlink()
    lab.refuse(f"not finished: {name}", "again", kind)
    dead = ("--ended", name)
    if lost and kind.startswith("pool-"):
        lab.refuse("must run again before the draw", "draw", task, *dead)
    if lost and kind in ("a", "b"):
        lab.refuse("lost runs did not run again", "export", kind, *dead)
    fail_reads(lab, name, ("again", kind, *dead), require)
    code, _, err = lab.run("again", kind, *dead)
    cut = [run for run in lab.cut if (ended.parent / run).is_dir()]
    named = all(f"{run}/agent/{RECORD_FILE} cannot be decoded" in err for run in cut)
    require("each_cut_record_is_named", code == 0 and named, err)
    jobs = sorted(lab.home.glob(f"{name}-again-*.json"))
    require("lost_runs_have_a_retry_job", bool(jobs) == lost)
    if jobs:
        texts = [job.read_text() for job in jobs]
        jobs[-1].unlink()
        if kind in ("a", "b"):
            left = f"not finished: {jobs[0].stem}" if jobs[1:] else "lost runs did not run again"
            lab.refuse(left, "export", kind, *dead)
        lab.expect("again", kind, *dead)
        require("an_interrupted_again_goes_on", [job.read_text() for job in jobs] == texts)
        lab.refuse("ran again once already", "again", kind, *dead)
        lab.refuse("is a retry", "again", jobs[0].stem.removeprefix("st-"))
        lab.refuse("never started", "again", kind, "--ended", jobs[0].stem)
        job = json.loads(texts[0])
        jobs[0].write_text(json.dumps({**job, "n_samples": job["n_samples"] + 1}))
        lab.refuse("is not its lost runs", "again", kind, *dead)
        jobs[0].write_text(texts[0])
        lab.done.add(f"retry {kind.split('-')[0]}")
    if jobs and kind.startswith("pool-"):
        lab.refuse(f"not finished: {jobs[0].stem}", "draw", task, *dead)
    if jobs and kind in ("a", "b"):
        lab.refuse(f"not finished: {jobs[0].stem}", "export", kind, *dead)
        done = lab.home / "supervisor-test" / f"export-{kind}.jsonl.done"
        require("an_incomplete_batch_is_not_done", not done.exists())
    ended.write_text(saved)
    return jobs


def finish(lab: Harbor, kind: str, require: Require) -> None:
    lab.refuse("does not exist", "again", "nothing")
    path = lab.home / f"st-{kind}.json"
    lab.refuse("not finished", "again", kind)
    lab.refuse("never started", "again", kind, "--ended", path.stem)
    lab.play(path)
    if kind.startswith("pool-") and not lab.broken:
        break_record(lab, path)
    base = Counter()
    for row in lab.truth:
        if row["job"] == f"st-{kind}" and row["reason"]:
            base[row["state"], row["move"]] += 1
    jobs = write_retries(lab, kind, bool(base), require)
    cells = Counter()
    for job in jobs:
        cells.update(export.expected_cells(json.loads(job.read_text())))
        lab.play(job, 0.05)
    require("only_lost_runs_run_again", cells == base, (cells, base))
    rows = [row for job in (path, *jobs) for row in export.job_rows(job)]
    seen = Counter(
        (
            row["state"],
            row["move"],
            row["unmeasured_reason"] or "",
            row["reward"] if row["graded"] else None,
        )
        for row in rows
    )
    require("each_run_is_exported_once", seen == lab.true_counts(f"st-{kind}"), seen)


def interrupt_draw(
    lab: Harbor, task: str, good: list[tuple[str, int, str]], count: int, require: Require
) -> None:
    trial, step, _ = random.Random(f"midgame-supervisor-test-1/{task}").sample(good, count)[1]
    states = lab.home / "states-st"
    (record,) = lab.home.glob(f"jobs/st-pool-{task}*/{trial}/agent/{RECORD_FILE}")
    saved = record.read_text()
    changed = json.loads(saved)
    changed["calls"][step]["input_tokens"] = 0
    record.write_text(json.dumps(changed))
    lab.refuse("has no input tokens", "draw", task)
    require("a_refused_draw_writes_no_state", not list(states.glob(f"{task}-*")))
    choice = lab.home / "supervisor-test" / f"choice-{task}.json"
    choice.unlink()
    record.write_text(saved)

    def full(*_args: object) -> None:
        raise OSError("the disk is full")

    with patched((driver, "write_final", full)):
        lab.refuse("the disk is full", "draw", task)
    left = sorted(states.glob(f"{task}-*"))
    require("an_interrupted_draw_leaves_states", len(left) == count, left)
    saved_choice = json.loads(choice.read_text())
    named = [name for name, _ in saved_choice["moments"]]
    require("the_choice_is_saved_first", trial in named and saved_choice["final"] == good[0][0])
    (left[0] / "environment" / START_FILE).unlink()
    other = states / f"{task}-zzzzzzz-s1"
    other.mkdir()
    lab.refuse("chose another moment", "draw", task)
    other.rmdir()
    text = choice.read_text()
    changed = {**saved_choice, "moments": [["gone__1234567", 1], *saved_choice["moments"][1:]]}
    choice.write_text(json.dumps(changed))
    lab.refuse("no usable record now", "draw", task)
    choice.write_text(text)
    lab.done.add("interrupt_draw")


def check_draw(lab: Harbor, task: str, count: int, require: Require) -> dict:
    good = []
    for job in sorted(lab.home.glob(f"st-pool-{task}*.json")):
        for row in export.job_rows(job):
            if row["graded"] and row["trial"] not in lab.cut and row["replies"] >= 2:
                place = lab.home / "jobs" / job.stem / row["trial"]
                record = json.loads((place / "agent" / RECORD_FILE).read_text())
                good.append((row["trial"], record["kept_step"], record["kept_image"]))
    if len(good) >= count:
        fail_reads(lab, f"st-pool-{task}", ("draw", task), require)
        interrupt_draw(lab, task, sorted(good), count, require)
    code, _, err = lab.run("draw", task)
    mine = [name for name in lab.cut if name.startswith(f"{task}__")]
    named = all(f"{name} (graded) has no readable" in err or f"{name} (unm" in err for name in mine)
    require("the_draw_names_each_broken_record", code == 0 and named, err)
    lab.refuse("drawn already", "draw", task)
    drawn = json.loads((lab.home / "supervisor-test" / f"draw-{task}.json").read_text())
    require("too_few_runs_leave", bool(drawn["leaves"]) == (len(good) < count), drawn["leaves"])
    if drawn["leaves"]:
        require("a_task_that_leaves_has_no_state", not drawn["moments"] and not drawn["origin"])
        return drawn
    rng = random.Random(f"midgame-supervisor-test-1/{task}")
    wanted = rng.sample(sorted(good), count)
    found = []
    for moment in drawn["moments"]:
        state = lab.home / "states-st" / moment["state"]
        start = json.loads((state / "environment" / START_FILE).read_text())
        require(
            "the_state_uses_its_image", f'"{moment["image"]}"' in (state / "task.toml").read_text()
        )
        found.append((moment["trial"], start["step"], moment["image"]))
    require("the_seeded_draw", found == wanted, (found, wanted))
    origin = lab.home / "states-st" / drawn["origin"]
    start = json.loads((origin / "environment" / START_FILE).read_text())
    good_origin = start == {"step": 0} and f'"base/{task}:1"' in (origin / "task.toml").read_text()
    require("restart_uses_the_original_files", good_origin and origin.name.endswith("-s0"))
    require("the_final_of_the_first_run", drawn["final"]["trial"] == min(good)[0], drawn["final"])
    return drawn


def check_strangers(lab: Harbor, task: str, path: Path) -> None:
    folder, other = lab.home / "jobs" / f"st-pool-{task}", lab.root / "other__ABC1234"
    trial = next(place for place in folder.iterdir() if (place / "config.json").exists())
    (other / "agent").mkdir(parents=True)
    names = {"kept_image": FOREIGN[0], "final_image": "", "image_problems": [], "kept_step": 2}
    (other / "agent" / RECORD_FILE).write_text(json.dumps({**names, "steps": [], "calls": []}))
    drawn = json.loads(path.read_text())
    path.write_text(json.dumps({**drawn, "remove": [FOREIGN[0]]}))
    stranger = folder / other.name
    stranger.mkdir()
    lab.refuse("belongs to no pool run", "remove", "--really")
    stranger.rmdir()
    (other / "config.json").write_text((trial / "config.json").read_text())
    stranger.symlink_to(other)
    lab.refuse("belongs to no pool run", "remove", "--really")
    stranger.unlink()
    shutil.copytree(other, stranger)
    config = json.loads((other / "config.json").read_text())
    config["task"]["path"] = f"/other/{task}"
    (stranger / "config.json").write_text(json.dumps(config))
    lab.refuse("belongs to no run of the job file", "remove", "--really")
    shutil.rmtree(stranger)


def check_removal(lab: Harbor, drawn: list[dict], require: Require) -> None:
    before = dict(lab.images)
    keep = {moment["image"] for item in drawn for moment in item["moments"]}
    keep |= {item["final"]["image"] for item in drawn if item["final"]}
    out = lab.expect("remove")
    require("a_dry_run_removes_nothing", lab.images == before and out.count("would remove") > 0)
    path = lab.home / "supervisor-test" / f"draw-{drawn[0]['task']}.json"
    saved = path.read_text()
    for name in (*FOREIGN, f"base/{drawn[0]['task']}:1"):
        item = json.loads(saved)
        path.write_text(json.dumps({**item, "remove": [*item["remove"], name]}))
        lab.refuse("belongs to no pool run", "remove", "--really")
    check_strangers(lab, drawn[0]["task"], path)
    path.write_text(saved)
    require("a_refused_removal_removes_nothing", lab.images == before)
    lab.expect("remove", "--really")
    cut = tuple(f"midgame/{name.lower().replace('__', '-')}:" for name in lab.cut)
    own = {name for name in before if name.startswith("midgame/task-") and not name.startswith(cut)}
    require("only_unused_images_go", set(before) - set(lab.images) == own - keep)


def check_batches(
    lab: Harbor, drawn: list[dict], bad: set[str], fewer: bool, require: Require
) -> None:
    if fewer:
        lab.refuse("--fewer goes on", "batch", "a")
    out = lab.expect("batch", "a", *(["--fewer"] if fewer else []))
    require("fewer_tasks_are_said", ("FEWER TASKS" in out) == fewer, out)
    lab.expect("batch", "b")
    jobs = [json.loads((lab.home / f"st-{name}.json").read_text()) for name in ("a", "b")]
    same = all(jobs[0][key] == jobs[1][key] for key in ("tasks", "agents", "n_samples"))
    require("both_batches_have_the_same_content", same)
    wanted = {}
    for item in drawn:
        if not item["leaves"] and item["task"] not in bad:
            wanted[item["origin"], "restart"] = 16
            for moment in item["moments"]:
                wanted |= {(moment["state"], move): 8 for move in ("keep", "clear")}
    cells = export.expected_cells(jobs[0])
    require("each_batch_has_its_runs", cells == wanted, cells)
    require("at_most_3_at_once", all(job["n_concurrent_trials"] == 3 for job in jobs))


def check_private(lab: Harbor, require: Require) -> None:
    text = (lab.home / "supervisor-test" / "export-a.jsonl").read_text()
    for secret in SECRETS:
        try:
            export.refuse_private(text + json.dumps({"exception_type": secret}), ("someuser",))
        except ValueError:
            continue
        require("private_text_is_refused", False, secret)
    for name in ("Zsk-abcdefghij012345678", "some-task__AbC1234", "Zhf-abcdefgh1234"):
        export.refuse_private(text + json.dumps({"trial": name}), ("someuser",))
    folder = next(path for path in (lab.home / "jobs" / "st-a").iterdir() if path.is_dir())
    result = folder / "result.json"
    saved = result.read_text() if result.exists() else None
    for kind, text in (
        ("ghp_abcdefgh1234", "private text"),
        ("run__ghp_abcdefgh1234", "private text"),
        ("Zghp_abcdefgh1234", "private text"),
        ("The agent said no", "not a plain name"),
        ("E" * 81, "not a plain name"),
        ("E." * 41, "not a plain name"),
    ):
        info = {"exception_type": kind, "exception_message": ""}
        result.write_text(json.dumps({"exception_info": info}))
        lab.refuse(text, "export", "a")
    if saved is None:
        result.unlink()
    else:
        result.write_text(saved)


def break_gates(lab: Harbor, drawn: list[dict]) -> tuple[set[str], set[str]]:
    early, late = set(), set()
    for item in drawn:
        kind = lab.rng.choice(("", "", "", "final", "size", "tokens"))
        if item["leaves"] or not kind:
            continue
        (late if kind == "tokens" else early).add(item["task"])
        if kind == "size":
            lab.images[item["moments"][-1]["image"]] = 1_300_000_001
        if kind == "tokens":
            lab.bad_tokens[item["moments"][0]["state"]] = lab.rng.choice(("st-a", "st-b"))
        if kind == "final":
            item["final"]["reward"] = 1 - item["final"]["reward"]
    return early, late


def play_finals(lab: Harbor, drawn: list[dict]) -> None:
    before = set(lab.home.glob("st-final*.json"))
    lab.expect("final")
    lab.refuse("without a replay job", "final")
    (path,) = set(lab.home.glob("st-final*.json")) - before
    for item in drawn:
        if item["final"]:
            key = (path.stem, item["final"]["state"], export.AS_IT_IS)
            lab.exact[key] = [bool(item["final"]["reward"])]
    lab.play(path, 0.0)


def check_ledger(lab: Harbor, ledger: Path) -> None:
    lines = ledger.read_text().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    broken = lab.root / "broken.jsonl"
    broken.write_text("".join(line for line in lines if json.loads(line)["job"] != rows[-1]["job"]))
    lab.refuse("the screen is not finished", "tasks", "--ledger", str(broken))
    place = next(place for place, row in enumerate(rows) if row["graded"])
    for changes, text in (
        ({"exception_type": "ChatError"}, "has an exception"),
        ({"reward": None}, "graded without a reward"),
        ({"graded": False}, "does not allow"),
        ({"unmeasured_reason": "disk"}, "does not allow"),
    ):
        changed = json.dumps({**rows[place], **changes}) + "\n"
        broken.write_text("".join([*lines[:place], changed, *lines[place + 1 :]]))
        lab.refuse(text, "tasks", "--ledger", str(broken))
    broken.write_text("".join([*lines, lines[place]]))
    lab.refuse("is listed twice", "tasks", "--ledger", str(broken))


def make_pools(lab: Harbor, tasks: list[str], count: int, require: Require) -> list[dict]:
    drawn = []
    for task in tasks:
        lab.expect("pool", task)
        kwargs = json.loads((lab.home / f"st-pool-{task}.json").read_text())["agents"][0]["kwargs"]
        record = {"record_one": "midgame-supervisor-test-1", "record_final": True}
        require("the_pool_agent", kwargs == {"steps_max": 24, **record}, kwargs)
        finish(lab, f"pool-{task}", require)
        drawn.append(check_draw(lab, task, count, require))
    return drawn


def replace(lab: Harbor, ledger: Path, gone: set[str], require: Require) -> list[str]:
    old = json.loads((lab.home / "supervisor-test" / "tasks.json").read_text())
    if set(old["in_band"]) - set(old["tasks"]) - set(old["without"]):
        lab.refuse("replace with tasks --without", "batch", "a")
        lab.refuse("replace with tasks --without", "batch", "a", "--fewer")
    lab.expect("tasks", "--ledger", str(ledger), "--without", *sorted(gone))
    new = json.loads((lab.home / "supervisor-test" / "tasks.json").read_text())
    wanted = [task for task in lab.band if task not in gone][: old["design_tasks"]]
    require("the_next_task_in_band", new["tasks"] == wanted, new)
    require("the_design_stays", new["design_tasks"] == old["design_tasks"], new)
    return [task for task in new["tasks"] if task not in old["tasks"]]


def settle(
    lab: Harbor, ledger: Path, drawn: list[dict], count: int, require: Require
) -> tuple[list[dict], set[str], set[str]]:
    items, gone, late, fresh = list(drawn), set(), set(), list(drawn)
    for _ in range(len(lab.tasks)):
        early, more = break_gates(lab, fresh)
        late |= more
        sizes = ("gates", "--sizes", str(lab.sizes()))
        lab.expect(*sizes)
        stay = [item for item in fresh if not item["leaves"]]
        if stay:
            play_finals(lab, fresh)
            lab.expect(*sizes)
        gone |= early | {item["task"] for item in fresh if item["leaves"]}
        added = replace(lab, ledger, gone, require) if gone & {i["task"] for i in fresh} else []
        fresh = make_pools(lab, added, count, require)
        items += fresh
        if not fresh:
            table = json.loads(lab.expect(*sizes, "--state-mb-max", "5000"))
            failed = [task for task, row in table.items() if "stored_state" in row["leaves"]]
            require("a_raised_limit_keeps_each_task", not failed, failed)
            lab.expect(*sizes)
            return items, gone, late
        lab.refuse("make it again", "batch", "a")
    raise AssertionError("the replacement of tasks does not end")


def check_first_count(lab: Harbor, task: str, require: Require) -> None:
    rows = export.job_rows(lab.home / "st-a.json")
    row = next(r for r in rows if r["task"] == task and r["move"] == "keep" and r["graded"])
    path = lab.home / "jobs" / "st-a" / row["trial"] / "agent" / RECORD_FILE
    saved = path.read_text()
    changed = json.loads(saved)
    changed["calls"][0]["input_tokens"] += 1
    path.write_text(json.dumps(changed))
    lab.expect("gates", "--sizes", str(lab.sizes()))
    table = json.loads((lab.home / "supervisor-test" / "gates.json").read_text())
    require("the_gate_compares_the_first_count", table[task]["tokens"][0] == "fail", table[task])
    for count in (0, None):
        changed["calls"][0]["input_tokens"] = count
        path.write_text(json.dumps(changed))
        rows = export.job_rows(lab.home / "st-a.json")
        again = next(r for r in rows if r["trial"] == row["trial"])
        good = again["unmeasured_reason"] == "missing" and not again["graded"]
        require("a_keep_run_without_a_count_is_unmeasured", good, again)
    result = path.parent.parent / "result.json"
    told = result.read_text()
    result.write_text(json.dumps({**json.loads(told), "agent_result": None}))
    for calls in ([], changed["calls"]):
        path.write_text(json.dumps({**changed, "calls": calls}))
        spent = next(
            r for r in export.job_rows(lab.home / "st-a.json") if r["trial"] == row["trial"]
        )
        good = spent["input_tokens"] is None and spent["output_tokens"] is None
        require("unknown_tokens_are_not_0", good, spent)
    result.write_text(told)
    lab.done.add("check_first_count")
    path.write_text(saved)


def check_gate_states(lab: Harbor, task: str, fewer: bool) -> None:
    path = lab.home / "supervisor-test" / "gates.json"
    saved = path.read_text()
    for gate in ("final_state", "stored_state"):
        table = json.loads(saved)
        table[task][gate] = ["unmeasured", ""]
        path.write_text(json.dumps(table))
        lab.refuse(f"gate {gate} is unmeasured", "batch", "a", *(["--fewer"] if fewer else []))
    path.write_text(saved)
    lab.done.add("check_gate_states")


def refresh_export(lab: Harbor, require: Require) -> None:
    done = lab.home / "supervisor-test" / "export-a.jsonl.done"
    real = driver.write_whole

    def full(path: Path, text: str) -> None:
        real(path, text)
        raise OSError("the disk is full")

    with patched((driver, "write_whole", full)):
        lab.refuse("the disk is full", "export", "a")
    require("an_interrupted_export_is_not_done", not done.exists())
    lab.expect("export", "a")
    lab.done.add("refresh_export")


def driver_run(lab: Harbor, band: int) -> tuple[list[dict], set[str]]:
    def require(invariant: str, good: bool, detail: object = "") -> None:
        lab.result.require("driver", invariant, good, detail)

    ledger = lab.screen(band)
    check_ledger(lab, ledger)
    lab.expect("tasks", "--ledger", str(ledger))
    lab.refuse("exists already", "tasks", "--ledger", str(ledger))
    chosen = json.loads((lab.home / "supervisor-test" / "tasks.json").read_text())
    size, count = (8, 3) if len(lab.band) >= 8 else (5, 4)
    wanted = lab.band[:size] if len(lab.band) >= 5 else []
    require("the_first_tasks_in_band", chosen["tasks"] == wanted, chosen)
    require("moments_of_a_task", chosen["moments_per_task"] == count)
    if not wanted:
        check_no_tasks(lab.home, lab.experiment, ledger, require)
        return [], set()
    plan = lab.experiment / "plan.md"
    plan.write_text(PLAN.replace("Text", "Other text"))
    lab.refuse("the freeze check fails: plan.md", "pool", wanted[0])
    plan.write_text(PLAN)
    for kind in ("pool", "final"):
        lab.refuse(f"there is no {kind} job", "export", kind)
    drawn = make_pools(lab, wanted, count, require)
    check_removal(lab, drawn, require)
    lab.refuse("does not exist", "batch", "a")
    drawn, gone, late = settle(lab, ledger, drawn, count, require)
    stay = [item for item in drawn if item["task"] not in gone]
    if not stay:
        lab.refuse("no task is left", "batch", "a", "--fewer")
        lab.expect("export", "pool")
        if any(item["final"] for item in drawn):
            lab.expect("export", "final")
        else:
            lab.refuse("there is no final job", "export", "final")
        check_all_left(lab.home, lab.experiment, ledger, lab.truth, require)
        return drawn, gone
    check_gate_states(lab, stay[-1]["task"], len(stay) != size)
    check_batches(lab, drawn, gone, len(stay) != size, require)
    for batch in ("a", "b"):
        finish(lab, batch, require)
        lab.expect("export", batch)
    fail_reads(lab, "st-a", ("export", "a"), require)
    lab.expect("export", "pool")
    lab.expect("export", "final")
    lines = (lab.home / "supervisor-test" / "export-final.jsonl").read_text().splitlines()
    spent = [json.loads(line)[key] for line in lines for key in ("input_tokens", "output_tokens")]
    require("a_final_check_costs_nothing", spent == [0] * len(spent), spent)
    check_private(lab, require)
    refresh_export(lab, require)
    check_first_count(lab, stay[-1]["task"], require)
    _, _, err = lab.run("gates", "--sizes", str(lab.sizes()))
    said = {task for task in lab.tasks if f"{task} fails the token gate after batch a and b" in err}
    require("a_late_gate_failure_is_said", said == late, err)
    table = json.loads((lab.home / "supervisor-test" / "gates.json").read_text())
    left = {task for task, row in table.items() if row["leaves"]}
    require("the_gates_find_each_bad_task", left == late, (left, gone, late))
    tasks = {item["task"]: item for item in stay if item["task"] not in late}
    check_report(lab.home, lab.experiment, ledger, lab.truth, tasks, require)
    return drawn, gone | late


def driver_case(result: Result) -> None:
    with (
        tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw,
        contextlib.redirect_stderr(io.StringIO()),
    ):
        lab = Harbor(result, Path(raw).resolve(), 12)
        lab.fault_rate = 0.1
        driver_run(lab, 6)
        missing = CASES - lab.done
        result.require("driver.case", "each_directed_case_runs", not missing, missing)
        result.scenarios += lab.runs


def driver_world(result: Result) -> None:
    rng = random.Random(f"midgame-driver-size/{result.seed}")
    with (
        tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw,
        contextlib.redirect_stderr(io.StringIO()),
    ):
        few = Harbor(result, Path(raw).resolve() / "few", 12)
        driver_run(few, rng.randint(0, 4))
        lab = Harbor(result, Path(raw).resolve() / "all", 12)
        driver_run(lab, rng.choice((5, 6, 8, 9)))
        result.scenarios += lab.runs
        result.events.append([lab.runs, len(lab.images)])
