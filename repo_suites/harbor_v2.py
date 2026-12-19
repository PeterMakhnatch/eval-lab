from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import builder, rt_common, rt_coord, spec

Row = dict[str, Any]
NAMESPACE = "org.evallab.repo-suites"
SCHEMA = "repo-suites.coordination.v1"
MAX_LOG_BYTES = 64 << 20
MAX_EVENTS = 50_000
MAX_RECEIPTS = 4095
HUB_ACTIONS = ("send", "recv", "claim", "release", "reserve", "task_add", "task_claim", "task_done", "push")
SCOPE = (
    "One step records one accepted seat event at the hub. A receipt records an inbox drain. "
    "It does not show model use. A quiet seat may have worked outside the hub. "
    "Status describes the seat process. The export omits prompts, message bodies, tool data, "
    "model calls, costs, tokens, times, parent links and other hub events."
)


class RosterMismatch(ValueError):
    pass


def _require(valid: bool, message: str) -> None:
    if not valid:
        raise ValueError(message)


def _events(run: Path, limit: int) -> list[Row]:
    path = run / "events.jsonl"
    _require(not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_LOG_BYTES,
             "missing, linked or oversized native event log")
    rows, error = rt_common.read_chain(path)
    _require(not error and 2 <= len(rows) <= min(MAX_EVENTS, limit), "invalid or too long native event chain")
    _require(rows[0]["kind"] == "world_started" and rows[-1]["kind"] == "world_closed" and
             rows[0]["seat"] is None and rows[-1]["seat"] is None, "expected a closed native run")
    _require(not any(row["kind"] in ("world_started", "world_closed") for row in rows[1:-1]),
             "unexpected world boundary")
    return rows


def _roster(world: Row, report: Row, max_seats: int) -> tuple[str, str, dict[str, str], str]:
    seats, stats = world.get("seats"), report.get("seats")
    if not isinstance(seats, list) or not 1 <= len(seats) <= max_seats or not isinstance(stats, dict):
        raise ValueError("missing or invalid native roster")
    _require(all(isinstance(s, str) and 0 < len(s) <= 128 for s in seats), "invalid hub seat")
    _require(len(set(seats)) == len(seats), "duplicate hub seat")
    _require(len(stats) <= max_seats and all(isinstance(v, dict) and v.get("seat", s) == s for s, v in stats.items()),
             "invalid seat result")
    task, mode = report.get("task"), report.get("mode", world.get("mode"))
    if not isinstance(task, str) or not task or world.get("task", task) != task or world.get("mode", mode) != mode:
        raise ValueError("hub and report task or mode differ")
    suite = next((s for s in builder.all_contents() if s.name == task), None)
    if suite and mode in suite.modes and set(spec.seats_for(suite, mode)) == set(seats):
        return suite.name, mode, {s: s for s in seats}, "catalog"
    aliases = {s: f"seat-{i}" for i, s in enumerate(seats, 1)}
    return "task-" + rt_common.sha256_text(task)[:16], mode if mode in spec.MODES else "unknown", aliases, "roster order"


def _receipt(pending: dict[str, str], data: Row) -> Row:
    ids = data.get("ids")
    _require(0 < len(pending) <= MAX_RECEIPTS and ids == list(pending), "receipt does not match the pending inbox")
    parts = []
    for sender, group in groupby(pending, key=pending.__getitem__):
        read = dict(senders=[dict(trajectory_id=sender)], message_ids=list(group))
        parts.append(dict(type="message_read", message_read=read))
    assert 0 < len(parts) <= len(pending)
    pending.clear()
    return parts[0] if len(parts) == 1 else dict(type="multi", multi=dict(actions=parts))


def _project(rows: list[Row], ids: dict[str, str]) -> tuple[dict[str, list[Row]], int, int]:
    steps: dict[str, list[Row]] = {s: [] for s in ids}
    inbox: dict[str, dict[str, str]] = {s: {} for s in ids}
    sent = received = 0
    for row in rows:
        seat, kind, data = row["seat"], row["kind"], row["data"]
        if kind not in HUB_ACTIONS or seat is None and kind == "task_add":
            continue
        _require(seat in ids, "hub action has no matching seat")
        key = f"wal-{row['seq']}"
        action: Row = dict(action_id=key, type="internal", name=kind)
        if kind == "send":
            target = data.get("to")
            _require(isinstance(target, str) and target in ids and target != seat, "invalid message recipient")
            sent += 1
            token = f"m{sent}"
            _require(data.get("id") == token, "unexpected or duplicate message ID")
            inbox[target][token] = ids[seat]
            send = dict(recipients=[dict(trajectory_id=ids[target])], message_id=token)
            action["canonical"] = dict(type="message_send", message_send=send)
        elif kind == "recv":
            received += len(inbox[seat])
            action["canonical"] = _receipt(inbox[seat], data)
        content = [dict(type="action", action_id=key)]
        steps[seat].append(dict(step_id=len(steps[seat]) + 1, source="agent", content=content, actions=[action]))
    assert sent == received + sum(map(len, inbox.values()))
    return steps, sent, received


def _task_links(rows: list[Row]) -> list[Row]:
    assert 2 <= len(rows) <= MAX_EVENTS
    hub = rt_coord.Coord(rows[0]["data"])
    tasks: dict[str, Row] = {}
    pushes: dict[tuple[str, str], int | None] = {}
    edges = 0
    for row in rows:
        seq, seat, kind, data = row["seq"], row["seat"], row["kind"], row["data"]
        if kind == "push" and isinstance(data.get("new"), str) and data["new"]:
            key = (seat, data["new"])
            pushes[key] = None if key in pushes else seq
        if kind not in ("task_add", "task_claim", "task_done"):
            continue
        name = data.get("id")
        _require(isinstance(name, str) and bool(rt_coord.ID_RE.fullmatch(name)), "invalid task handle")
        if kind == "task_add":
            needs = data.get("needs")
            _require(isinstance(needs, list) and "owner" in data, "invalid dependency list")
            edges += len(needs)
            _require(len(tasks) < 4096 and edges <= 8192, "task link limit exceeded")
            status, _, _ = hub.task_add(seat or "", data)
            _require(status == 200, "invalid task declaration")
            tasks[name] = dict(add=seq, system=seat is None, needs=[tasks[k]["add"] for k in needs],
                               claim=None, done=None, cited_push=None)
        elif kind == "task_claim":
            status, _, events = hub.task_claim(seat, name)
            _require(status == 200 and len(events) == 1, "invalid or duplicate task claim")
            tasks[name]["claim"] = seq
        else:
            _require("from" in data and "result" in data, "missing completion fields")
            status, _, events = hub.task_done(seat, data)
            _require(status == 200 and len(events) == 1, "invalid or unclaimed task completion")
            tip = data["from"]
            cited = pushes.get((seat, tip)) if isinstance(tip, str) else None
            tasks[name].update(done=seq, cited_push=cited)
        hub.apply(row)
    assert len(tasks) == len(hub.tasks)
    return list(tasks.values())


def _seat_result(name: str, stats: Row) -> tuple[Row, str]:
    timed_out, code = stats.get("timed_out", False), stats.get("exit_code")
    _require(isinstance(timed_out, bool) and (code is None or type(code) is int), "invalid seat outcome")
    record: Row = {"seat": name}
    if timed_out or code:
        record["exception_info"] = {"exception_type": "AgentTimeoutError" if timed_out else "NativeSeatExitError"}
        return record, "failed"
    return record, "completed" if code == 0 else "unknown"


def _outcome(stats: Row) -> str:
    _, status = _seat_result("process", stats)
    return "timed_out" if stats.get("timed_out") else status


def _review(report: Row, names: dict[str, str], mode: str, models: Row, include: bool) -> Row:
    writers, stats = set(names), report["seats"]
    if include and report.get("orchestration_mode") == "team-falsify":
        second = {s + "_pass2" for s in writers}
        if (mode != "team" or "falsifier" in writers or writers & second
                or set(models) != writers | {"falsifier"} or not writers <= stats.keys()):
            raise RosterMismatch("invalid team-falsify roster")
        auxiliary = set(stats) - writers
        if not auxiliary and report.get("error") and report.get("reward") is None:
            return dict(falsifier="not_recorded", second_pass={})
        if auxiliary not in ({"falsifier"}, second | {"falsifier"}):
            raise RosterMismatch("unexpected team-falsify processes")
        reviewer = _outcome(stats["falsifier"])
        again = {}
        if second <= auxiliary:
            if reviewer != "completed":
                raise RosterMismatch("second pass without a completed falsifier")
            again = {names[s]: _outcome(stats[s + "_pass2"]) for s in names}
        return dict(falsifier=reviewer, second_pass=again)
    if writers != set(stats):
        raise RosterMismatch("hub and report rosters differ")
    if not set(models) <= writers:
        raise RosterMismatch("unexpected model seat")
    return {}


def _writer(name: str, stats: Row, second: str | None) -> tuple[Row, str]:
    record, status = _seat_result(name, stats)
    if second == "timed_out" or second == "failed" and status != "failed":
        return _seat_result(name, dict(exit_code=1, timed_out=second == "timed_out"))
    if second == "unknown" and status != "failed":
        status = "unknown"
    return record, status


def _encoded(data: Row) -> bytes:
    return (rt_common.canon(data) + "\n").encode()


def _document(session: str, identity: str, name: str, status: str, steps: list[Row], source: Row) -> bytes:
    assert identity and session and name and len(steps) <= MAX_EVENTS
    meta = dict(schema_version="ATIF-v2.0", document_type="trajectories", extensions={NAMESPACE: source})
    ids = dict(session_id=session, trajectory_id=identity)
    trace = dict(agent=dict(name=name), status=status, step_count=len(steps))
    header = [_encoded(dict(type="meta", meta=meta)), _encoded(dict(type="trajectory", **ids, trajectory=trace))]
    return b"".join([*header, *(_encoded(dict(type="step", **ids, step=step)) for step in steps)])


def _files(rows: list[Row], report: Row, max_seats: int, *, include_team_falsify: bool,
           task_links: bool = False) -> tuple[str, dict[Path, bytes], Row]:
    head = rows[-1]["entry_hash"]
    ok = report.get("chain_ok")
    _require(report.get("wal_head", head) == head and (ok is None or ok is True),
             "native report disagrees with the event chain")
    task, mode, names, naming = _roster(rows[0]["data"], report, max_seats)
    trial = f"{task}__{head[:24]}"
    ids = {s: f"{trial}:{name}" for s, name in names.items()}
    steps, sent, received = _project(rows, ids)
    count = sum(map(len, steps.values()))
    reward = report.get("reward")
    _require(reward is None or type(reward) is int and 0 <= reward < 1 << 53
             or type(reward) is float and reward >= 0 and math.isfinite(reward), "invalid saved reward")
    valid = reward is not None and not report.get("error") and report.get("reward_valid", True) is True
    models = report.get("seat_models", {})
    _require(isinstance(models, dict) and len(models) <= max_seats, "invalid model roster")
    review = _review(report, names, mode, models, include_team_falsify)
    scope = SCOPE
    if review:
        scope += (" Team-falsify writers share one trajectory across passes. A failed pass marks that writer failed."
                  " The falsifier has no hub seat. See team_falsify in result.json for separate process outcomes.")
    provenance = dict(schema=SCHEMA, projection="coordination-only", scope=scope, wal_head=head, mode=mode,
                      seat_names=naming, report_link="wal_head" if "wal_head" in report else "same directory")
    board = _task_links(rows) if task_links else None
    if board is not None:
        provenance["task_links_sha256"] = rt_common.sha256_text(rt_common.canon(board))
    source = dict(**provenance, events_total=len(rows), events_exported=count, events_omitted=len(rows) - count,
                  messages_sent=sent, messages_received=received)
    files, seats = {}, []
    for seat, name in names.items():
        record, status = _writer(name, report["seats"][seat], review.get("second_pass", {}).get(name))
        seats.append(record)
        path = Path("seats") / name / "agent/trajectory.atif.jsonl"
        files[path] = _document(trial, ids[seat], name, status, steps[seat], provenance)
    result: Row = dict(trial_name=trial, task_name=task, source=SCHEMA, seat_results=seats, reward_valid=valid,
                       config=dict(participants=[dict(seat=name) for name in names.values()]),
                       verifier_result=dict(rewards=dict(reward=reward)), projection=source)
    if board is not None:
        result["task_links"] = board
    if review:
        result["team_falsify"] = review
    if report.get("error"):
        result["exception_info"] = dict(exception_type="NativeRunError")
    files[Path("result.json")] = _encoded(result)
    summary = dict(trial_name=trial, task=task, reward=reward, reward_valid=valid, seat_count=len(names), **source)
    if review:
        summary["team_falsify"] = review
    return trial, files, summary


def _same_trial(trial: Path, files: dict[Path, bytes]) -> bool:
    if trial.is_symlink() or not trial.is_dir():
        return False
    expected = {item for file in files for item in (file, *file.parents)} - {Path(".")}
    queue = [trial]
    seen = 0
    for index in range(len(expected) + 1):
        if index == len(queue):
            break
        for path in queue[index].iterdir():
            seen += 1
            rel = path.relative_to(trial)
            if seen > len(expected) or rel not in expected or path.is_symlink():
                return False
            if rel not in files:
                if not path.is_dir():
                    return False
                queue.append(path)
            elif not path.is_file() or path.stat().st_size != len(files[rel]) or path.read_bytes() != files[rel]:
                return False
    return seen == len(expected)


def _stage(folder: Path, existing: Path, files: dict[Path, bytes]) -> bool:
    if existing.is_symlink() or existing.exists():
        if not _same_trial(existing, files):
            raise FileExistsError("different or unsafe export already exists")
        return False
    for path, data in files.items():
        dest = folder / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as handle:
            handle.write(data)
    return True


def export(runs: list[Path], out: Path, read_report: Callable[[Path], Row], limit: int, max_seats: int,
           *, skip_roster_mismatch: bool, include_team_falsify: bool = False, task_links: bool = False) -> Row:
    _require(bool(runs), "no native runs with a report and event log")
    destination = out.resolve()
    _require(not out.is_symlink() and not any(destination.is_relative_to(run) for run in runs),
             "use a separate export directory")
    out.mkdir(parents=True, exist_ok=True)
    summaries: dict[str, Row] = {}
    skipped: Counter[str] = Counter()
    staged = []
    with TemporaryDirectory(prefix=".coordination-", dir=out) as temp:
        for run in runs:
            try:
                name, files, summary = _files(_events(run, limit), read_report(run), max_seats,
                                              include_team_falsify=include_team_falsify, task_links=task_links)
            except RosterMismatch as error:
                if not skip_roster_mismatch:
                    raise
                skipped[str(error)] += 1
                continue
            _require(name not in summaries, "duplicate native event chains")
            if _stage(Path(temp) / name, out / name, files):
                staged.append(name)
            summaries[name] = summary
        for name in staged:
            (Path(temp) / name).rename(out / name)
    _require(bool(summaries), "no compatible rosters in selected runs")
    assert len(summaries) + skipped.total() == len(runs)
    return dict(schema=SCHEMA, atif_version="ATIF-v2.0", scope=SCOPE, selected=len(runs), skipped=dict(skipped),
                trial_count=len(summaries), trials=list(summaries.values()))


def format_summary(trials: list[Row], selected: int, skipped: dict[str, int]) -> str:
    exclusions = []
    for reason, n in sorted(skipped.items()):
        detail = "a model names an extra seat" if reason == "unexpected model seat" else reason
        exclusions.append(f"Skipped {n} {'run' if n == 1 else 'runs'} because {detail}.")
    if "task_links_sha256" in trials[0]:
        exclusions.append("Each result links task claims to prerequisite completions. A citation does not prove file use.")
    reviews = [trial["team_falsify"] for trial in trials if "team_falsify" in trial]
    if reviews:
        counts = Counter(entry["falsifier"] for entry in reviews)
        again = sum(bool(entry["second_pass"]) for entry in reviews)
        states = ", ".join(f"{name} {counts[name]}" for name in sorted(counts))
        exclusions.append(f"Team-falsify runs {len(reviews)}. Falsifier outcomes include {states}. "
                          f"Runs with a second writing pass {again}. Only writers have hub trajectories.")
    lines = ["# Harbor ATIF v2 coordination export", "", SCOPE, "",
             f"Exported {len(trials)} of {selected} selected runs.", *exclusions, "",
             "| Trial | Mode | Reward | Seats | Events kept | Inbox receipts / sends |",
             "| --- | --- | ---: | ---: | ---: | ---: |"]
    for trial in trials:
        reward = trial["reward"] if trial["reward_valid"] else "unmeasured"
        lines.append(f"| {trial['trial_name']} | {trial['mode']} | {reward} | {trial['seat_count']} | "
                     f"{trial['events_exported']}/{trial['events_total']} | "
                     f"{trial['messages_received']}/{trial['messages_sent']} |")
    return "\n".join(lines) + "\n"
