from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from tidegauge import atif_v2 as v2
from tidegauge import load, receipt_timing, task_links
from tidegauge.atif import read_trajectory
from tidegauge.model import Problem, Trial

HELP = "audit Harbor seats, delegated work, copied steps and message references in ATIF v2"
DESCRIPTION = """Which seats have their own recorded work?
Inspect a Harbor job, a trial, or one consolidated ATIF v2 file.
The reader keeps retries, branches and subagents separate from the Harbor roster.
A matching send and read is evidence of a shared message reference only.
Exit 1 with --strict when evidence is missing, ambiguous or interrupted.
"""
LIMIT = "Matching message IDs do not establish acceptance, execution or the cause of a reward."
Row = dict[str, Any]
MAX_TRIALS = 4096
MAX_DOCUMENTS = 16384
MAX_LINKS = 100000


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", nargs="?", type=Path, help="Harbor job, trial or ATIF v2 trajectory file")
    parser.add_argument("--demo", action="store_true", help="compare reviews after cancellation of a reviewer or a branch (--subagents)")
    parser.add_argument("--json", action="store_true", help="print counts and source hashes without messages or tool inputs")
    parser.add_argument("--timing", action="store_true", help="compare receipts with final pushes and count omitted hub events"
                        " in Eval Lab coordination exports only")
    parser.add_argument("--pair-timing", action="store_true",
                        help="include timing and separate each sender's receipts at the same recipient")
    parser.add_argument("--task-links", action="store_true",
                        help="compare dependent claims with prerequisite completions, receipts and final pushes")
    parser.add_argument("--by-session", action="store_true",
                        help="inspect roots per explicit session in one consolidated file, with hashed IDs")
    parser.add_argument("--subagents", action="store_true",
                        help="flag interrupted or unresolved subagents and completions without their own agent steps")
    parser.add_argument("--strict", action="store_true", help="exit 1 on inspection flags or unknown requested timing")


def _details(doc: v2.Document) -> Row:
    nodes, roots = list(doc.nodes.values()), doc.roots
    reasons = Counter(n.reason for n in nodes if n.parent)
    return dict(version=doc.version, sha256=doc.sha256, converted_from=doc.converted_from, sessions=len(doc.sessions),
                trajectories=len(nodes), roots=len(roots), steps=sum(n.count for n in nodes),
                copied_steps=sum(n.copies for n in nodes), agent_steps=sum(n.agents for n in nodes),
                root_agent_steps=sum(n.owned for n in roots), delegated_steps=sum(n.delegates for n in nodes),
                metered_records=len(doc.calls), metered_calls=sum(c.llm_calls or 0 for c in doc.calls),
                unmetered_calls=doc.unmetered,
                subagents=reasons["subagent"], retries=reasons["retry"], rewinds=reasons["rewind"],
                candidates=reasons["candidate"], cancelled=sum(n.status == "cancelled" for n in nodes),
                external_parents=sum(n.parent is not None and n.parent not in doc.nodes for n in nodes),
                cancelled_roots=sum(n.status == "cancelled" for n in roots),
                limited_roots=sum(n.status in v2.LIMITED for n in roots),
                failed_roots=sum(n.status == "failed" for n in roots), unknown_records=doc.unknown)


def _subagent_details(doc: v2.Document) -> Row:
    helpers = [n for n in doc.nodes.values() if n.parent and n.reason == "subagent"]
    states = Counter(n.status for n in helpers)
    counts = dict(completed=states["completed"], cancelled=states["cancelled"], failed=states["failed"],
                  limited=sum(states[k] for k in v2.LIMITED))
    counts["unresolved"] = sum(states.values()) - sum(counts.values())
    inactive = sum(n.status == "completed" and n.owned == 0 for n in helpers)
    assert 0 <= inactive <= counts["completed"]
    assert counts["unresolved"] >= 0 and sum(counts.values()) == len(helpers)
    return dict(subagent_status=counts, completed_subagents_without_own_steps=inactive)


def _document(path: Path, *, observe: v2.Observer | None = None) -> tuple[Row, v2.Document | None]:
    try:
        doc = v2.read_document(path, observe=observe)
    except v2.Invalid as error:
        return {"problem": str(error)}, None
    except (OSError, TypeError, ValueError, OverflowError, RecursionError):
        return {"problem": "unreadable trace"}, None
    return _details(doc), doc


def _seat(trial: Trial, seat: str | None, *, observe: v2.Observer | None = None) -> tuple[Row, v2.Document | None]:
    if seat is not None and (not load.SEAT_NAME.fullmatch(seat) or seat in (".", "..")):
        return {"problem": "invalid seat"}, None
    parent = trial.path if seat is None else trial.path / "seats" / seat
    if seat and not load._has_dir(trial.path / "seats"):
        return {"problem": "no seat directory"}, None
    if not load._has_dir(parent) or not load._has_dir(parent / "agent"):
        return {"problem": "missing agent directory"}, None
    folder = parent / "agent"
    v1, native, events = (folder / name for name in (v2.V1, v2.NATIVE, v2.EVENTS))
    if any(p.is_symlink() for p in (v1, native, events)):
        return {"problem": "symlink in evidence"}, None
    if native.is_file():
        info, doc = _document(native, observe=observe)
        info.update(v1_also_present=v1.is_file(), events_present=events.is_file())
        return info, doc
    legacy = read_trajectory(parent)
    if legacy is None:
        return {"problem": "missing trace"}, None
    if legacy.problem:
        return {"problem": legacy.problem}, None
    return dict(version=legacy.schema_version, root_agent_steps=legacy.agent_steps, steps=legacy.n_steps,
                subagents=legacy.subagents, events_present=events.is_file(), v1_only=True), None


def _matches(a: v2.Message, b: v2.Message) -> bool:
    if a.unusable or b.unusable or not a.message or a.origin == b.origin:
        return False
    return b.origin in a.peers and b.peers == {a.origin}


def _links(docs: dict[str, v2.Document]) -> Row:
    locations = Counter(key for doc in docs.values() for key in doc.nodes)
    paired: Counter[tuple[str, str]] = Counter()
    grouped: dict[tuple, list[tuple[str, v2.Message, bool]]] = defaultdict(list)
    total = ignored = linked_sends = ineligible = 0
    for actor, doc in docs.items():
        one_root = len(doc.roots) == 1
        for m in doc.messages:
            total += 1
            if total > MAX_LINKS:
                raise ValueError("too many message references in one trial")
            owned = one_root and locations[m.origin] == 1 and not doc.nodes[m.origin].parent
            if not m.message or not owned:
                ignored += 1
            if m.unusable:
                ineligible += 1
            grouped[m.channel, m.thread, m.message].append((actor, m, owned))
    for entries in grouped.values():
        sends = [(a, m, own) for a, m, own in entries if m.sending]
        if len(sends) != 1 or not sends[0][2]:
            continue
        first, sent, _ = sends[0]
        readers = {a for a, m, own in entries
                   if own and not m.sending and a != first and _matches(sent, m)}
        if readers:
            linked_sends += 1
        for second in readers:
            paired[first, second] += 1
    matched = sum(paired.values())
    used = matched + linked_sends
    assert 0 <= linked_sends <= matched and used + ignored <= total
    return dict(references=total, matched=matched, matched_sends=linked_sends,
                matched_references=used, unmatched_references=total - used,
                unattributed_references=ignored, ineligible_references=ineligible,
                seat_pairs=[dict(sender=a, reader=b, count=n)
                for (a, b), n in sorted(paired.items())])


def _flags(row: Row) -> list[str]:
    result = []
    if row.get("native_atif_v2") == "written_partial":
        result.append("partial_export")
    if row.get("native_atif_v2") == "invalid":
        result.append("invalid_export_status")
    if row.get("problem"):
        return [*result, "unavailable"]
    if row.get("v1_only"):
        result.append("v1_only")
    elif row.get("roots") != 1:
        result.append("ambiguous_root")
    if not row.get("root_agent_steps"):
        result.append("no_root_activity")
    if any(row.get(k) for k in ("cancelled_roots", "failed_roots", "limited_roots", "seat_exception")):
        result.append("interrupted")
    outcomes = row.get("subagent_status", {})
    if any(outcomes.get(k) for k in ("cancelled", "failed", "limited")):
        result.append("interrupted_subagent")
    if outcomes.get("unresolved"):
        result.append("unresolved_subagent")
    if row.get("completed_subagents_without_own_steps"):
        result.append("subagent_completion_without_activity")
    if row.get("shared_identity"):
        result.append("shared_identity")
    if row.get("ambiguous_identity"):
        result.append("ambiguous_identity")
    if row.get("duplicate_trace"):
        result.append("duplicate_trace")
    return result


SESSION_LIMIT = ("Session fingerprints group explicit trajectory session IDs. They do not prove that work was independent. "
                 "Counts exclude copied and delegated steps from root activity. This view does not attribute cost or reward.")


def _partition(doc: v2.Document, copies: set[tuple[str, str]], subagents: bool) -> list[Row]:
    by_session: dict[str | None, list[v2.Node]] = {sid: [] for sid in doc.sessions}
    for node in doc.nodes.values():
        by_session.setdefault(node.session, []).append(node)
    extra: dict[str | None, set[str]] = defaultdict(set)
    for dst, src in copies:
        sid = doc.nodes[dst].session
        if src not in doc.nodes:
            extra[sid].add("unresolved_copy")
        elif doc.nodes[src].session != sid:
            extra[sid].add("cross_session_copy")
    rows = []
    for sid, nodes in by_session.items():
        issues = extra[sid]
        if sid is None:
            issues.add("unscoped")
        if not nodes:
            issues.add("empty_session")
        for node in nodes:
            if node.parent:
                if node.parent not in doc.nodes:
                    issues.add("external_parent")
                elif doc.nodes[node.parent].session != sid:
                    issues.add("cross_session_parent")
            elif node.status != "completed" and node.status not in v2.INTERRUPTED:
                issues.add("unresolved_root")
        part = v2.Document(doc.version, doc.converted_from, nodes={n.identity: n for n in nodes})
        data = _details(part)
        keys = ("roots", "trajectories", "steps", "root_agent_steps", "agent_steps", "delegated_steps", "copied_steps",
                "cancelled_roots", "failed_roots", "limited_roots", "subagents", "candidates", "retries", "rewinds")
        row = {k: data[k] for k in keys}
        if subagents:
            row.update(_subagent_details(part))
        pin = hashlib.sha256(sid.encode()).hexdigest() if sid is not None else None
        row.update(session_sha256=pin, declared=sid in doc.sessions, flags=sorted(issues | set(_flags(row))))
        rows.append(row)
    return sorted(rows, key=lambda row: row["session_sha256"] or "")


def _sessions(path: Path, subagents: bool) -> Row:
    if path.is_symlink() or ".." in path.parts or not path.is_file():
        raise ValueError("use a regular consolidated ATIF v2 file for --by-session")
    copies: set[tuple[str, str]] = set()

    def observe(record: Row, messages: list[v2.Message]) -> None:
        if record.get("type") == "step":
            source = record["step"].get("original_trajectory_id")
            if source is not None:
                copies.add((record["trajectory_id"], source))
                if len(copies) > MAX_LINKS:
                    raise v2.Invalid("too many copy references")

    data, doc = _document(path, observe=observe)
    if doc is None:
        raise ValueError("cannot read consolidated ATIF v2 sessions")
    rows = _partition(doc, copies, subagents)
    flags = ["unknown_records"] if doc.unknown else []
    attention = sum(bool(row["flags"]) for row in rows)
    assert sum(row["trajectories"] for row in rows) == len(doc.nodes)
    assert sum(row["root_agent_steps"] for row in rows) == data["root_agent_steps"]
    return dict(schema="tidegauge.lineage.sessions.v1", sha256=doc.sha256, groups=rows, flagged_groups=attention,
                sessions=sum(row["session_sha256"] is not None for row in rows), flags=flags, limitation=SESSION_LIMIT,
                trajectories=len(doc.nodes), root_agent_steps=data["root_agent_steps"], inspect=bool(attention or flags))


def _session_text(report: Row) -> str:
    lines = [f'{report["sessions"]} session IDs · {report["flagged_groups"]} groups need inspection',
             "Session SHA256  Roots   Trajectories   Own root steps   Flags"]
    for group in report["groups"]:
        pin = group["session_sha256"] or "unscoped"
        flags = ", ".join(group["flags"]) or "ok"
        lines.append(f'{pin[:12]:14} {group["roots"]:6} {group["trajectories"]:14} {group["root_agent_steps"]:16}   {flags}')
    if report["flags"]:
        lines.append("Document flags · " + ", ".join(report["flags"]))
    return "\n".join([*lines, SESSION_LIMIT])


def _trial(trial: Trial, *, timing: bool = False, pairs: bool = False, tasks: bool = False,
           subagents: bool = False) -> Row:
    projected = trial.source == receipt_timing.SCHEMA
    tracker = receipt_timing.Tracker(trial, timing=timing) if timing or projected else None
    seats, docs = {}, {}
    nodes = references = 0
    for name in trial.seats or (None,):
        key = name or "single"
        observe = partial(tracker.record, key) if tracker and projected else None
        data, doc = _seat(trial, name, observe=observe)
        if tracker and not tracker.reason and (data.get("v1_also_present") or data.get("events_present")):
            tracker.reason = "ambiguous_trace"
        if doc is not None:
            if subagents:
                data.update(_subagent_details(doc))
            nodes += len(doc.nodes)
            references += len(doc.messages)
            if references > MAX_LINKS or nodes > MAX_DOCUMENTS:
                raise ValueError("too many message references or trajectories in one trial")
            doc.calls.clear()
            doc.sessions.clear()
            for node in doc.nodes.values():
                node.action_ids.clear()
            docs[key] = doc
        if name is not None and name in trial.native_atif_v2:
            data["native_atif_v2"] = trial.native_atif_v2[name]
        data["seat_exception"] = bool(name and name in trial.seat_exceptions)
        seats[key] = data
    hashes = Counter(doc.sha256 for doc in docs.values())
    identities = Counter(key for doc in docs.values() for key in doc.identities())
    nested = {n.identity for doc in docs.values() for n in doc.nodes.values() if n.parent is not None}
    ambiguous = v2.ambiguous_ids(identities, nested)
    for name, data in seats.items():
        keys = docs[name].identities() if name in docs else ()
        data["shared_identity"] = any(key[0] is not None and identities[key] > 1 for key in keys)
        data["ambiguous_identity"] = any(name_id in ambiguous for _, name_id in keys)
        data["duplicate_trace"] = hashes[data.get("sha256")] > 1
        data["flags"] = _flags(data)
    links = _links(docs)
    flagged = bool(trial.roster_issues or any(row["flags"] for row in seats.values()))
    result = dict(trial=trial.trial_name, task=trial.task_name, reward=trial.reward, reward_valid=trial.valid,
                  seats=seats, has_roster_issue=bool(trial.roster_issues), messages=links, inspect=flagged)
    if tracker and tracker.review is not None:
        result["team_falsify"] = tracker.review
        result["inspect"] = flagged or bool(tracker.review["flags"])
    if tracker and tracker.invalid_reward_flag:
        result.update(invalid_reward_flag=True, inspect=True)
    if tracker and timing:
        result["timing"] = tracker.finish(docs, links, pairs=pairs)
        if tasks:
            result["task_links"] = task_links.inspect(tracker, result["timing"])
    return result


def inspect(path: Path, *, timing: bool = False, pairs: bool = False, tasks: bool = False,
            subagents: bool = False) -> Row:
    pairs = pairs or tasks
    timing = timing or pairs
    if path.is_symlink() or ".." in path.parts:
        raise ValueError("use a real file or directory without traversal")
    if path.is_file():
        data, doc = _document(path)
        if subagents and doc is not None:
            data.update(_subagent_details(doc))
        data["flags"] = _flags(data)
        single = dict(schema="tidegauge.lineage.v1", document=data, inspect=bool(data["flags"]), limitation=LIMIT)
        if timing:
            single["timing"] = receipt_timing.unknown("trial_required")
        if tasks:
            single["task_links"] = receipt_timing.unknown("trial_required")
        return single
    if not path.is_dir():
        raise ValueError("missing Harbor directory or trajectory file")
    trials, problems, documents, pair_count = [], 0, 0, 0
    for index, item in enumerate(load.walk(path)):
        if index >= MAX_TRIALS * 2:
            raise ValueError("job exceeds report limits")
        if isinstance(item, Problem):
            problems += 1
        elif isinstance(item, Trial):
            documents += max(1, len(item.seats))
            if len(trials) >= MAX_TRIALS or documents > MAX_DOCUMENTS:
                raise ValueError("too many trials or seats")
            trial = _trial(item, timing=timing, pairs=pairs, tasks=tasks, subagents=subagents)
            if pairs:
                pair_count += len(trial["timing"].get("pairs", []))
                if tasks:
                    pair_count += len(trial["task_links"].get("links", []))
                if pair_count > MAX_LINKS:
                    raise ValueError("too many links for one timing report")
            trials.append(trial)
    if not trials and not problems:
        raise ValueError("no Harbor trials found")
    flagged = sum(t["inspect"] for t in trials)
    positive = sum(t["inspect"] and t["reward_valid"] and t["reward"] is not None and t["reward"] > 0 for t in trials)
    report = dict(schema="tidegauge.lineage.v1", trials=trials, problems=problems, inspect=bool(flagged or problems),
                  flagged=flagged, flagged_positive=positive, limitation=LIMIT)
    if any("team_falsify" in trial for trial in trials):
        report["review_limitation"] = "A completed reviewer process does not establish that a useful check ran."
    if timing:
        report["timing"] = receipt_timing.aggregate(trials, problems)
    if tasks:
        report["task_links"] = task_links.aggregate(trials, problems)
    return report


def _line(data: Row) -> str:
    filtered = " (ATIF v2 filtered)" if data.get("native_atif_v2") == "filtered" else ""
    if data.get("problem"):
        return "unavailable " + ascii(data["problem"]) + filtered
    tags = (", ".join(data["flags"]) or "recorded") + filtered
    if "subagent_status" in data and data["subagents"]:
        counts = data["subagent_status"]
        tags += "   subagent records   " + "   ".join(f"{key} {n}" for key, n in counts.items() if n)
        if inactive := data["completed_subagents_without_own_steps"]:
            tags += f"   completed without own agent steps {inactive}"
    if "partial_export" in data["flags"]:
        tags += " (child calls may be missing)"
    return (f"{ascii(data['version'])}   root steps {data['root_agent_steps']}   subagents {data['subagents']}   "
            f"retries {data.get('retries', '?')}   copied {data.get('copied_steps', '?')}   {tags}")


def _coverage(row: Row) -> str:
    summary = (f"Hub events   included {row['included']} of {row['total']}   "
               f"run boundaries omitted {row['boundaries']}   other events omitted {row['other_omitted']}")
    if not row["other_omitted"]:
        return summary
    if "trials_with_other_omissions" in row:
        summary += f"   trials with other omissions {row['trials_with_other_omissions']}"
    return (f"{summary}\nOther omissions   before first push {row['before_first_push']}   "
            f"between pushes {row['between_pushes']}   after last push {row['after_last_push']}   "
            f"no recorded push {row['no_push']}\nThese counts cannot identify the omitted events.")


def _timing(row: Row) -> str:
    if "counts" not in row:
        return "Receipt timing unknown (" + row.get("reason", "no verified trials") + ")"
    counts = row["counts"]
    return (f"{_coverage(row['hub_events'])}\n"
            f"Sent before recipient's last push   received before {counts['receipt_before_last_push']}   "
            f"received later {counts['receipt_after_last_push']}   no receipt {counts['missing_receipt']}\n"
            f"Sent after recipient's last push {counts['send_after_last_push']}   "
            f"of these without a receipt {row['outstanding_after_last_push']}\n"
            f"Sent to recipients with no observed push {counts['no_observed_push']}")


def _pair_text(timing: Row) -> list[str]:
    result = []
    for row in timing.get("pairs", ()):
        path = f"{ascii(row['sender'])} -> {ascii(row['reader'])}"
        note = "   another sender arrived before the push" if row["timely_peer"] else ""
        before = "no observed push" if row["last_push"] is None else f"{row['before_push']} before the last push"
        result.append(f"  {path}   {row['matched']} receipts   {before}{note}")
    return result


def _pair_totals(groups: Row) -> list[str]:
    lines = ["Matched sender and recipient pairs, counted once per trial"]
    for name, counts in groups.items():
        group = "All" if name == "all" else "Positive reward"
        lines.append(f"  {group}   {counts['matched']} matched   {counts['timely']} received before the last push"
                     f"   {counts['late_only']} only later   {counts['no_push']} no observed push")
        lines.append(f"  {counts['late_with_timely_peer']} late pairs had another sender reach the same reader"
                     " before its last push.")
    return lines


def _review_line(review: Row) -> str:
    if "falsifier" not in review:
        return "  Reviewer status unavailable   invalid_review_status"
    flags = "   " + ", ".join(review["flags"]) if review["flags"] else ""
    writers = ", ".join(f"{ascii(name)} {status}" for name, status in review["second_pass"].items())
    return f"  Reviewer {review['falsifier']}   second pass {writers or 'none recorded'}{flags}"


def _text(report: Row) -> str:
    if "document" in report:
        extra = "\n" + _timing(report["timing"]) if "timing" in report else ""
        return _line(report["document"]) + extra + "\n" + LIMIT
    lines = ["Scripted Harbor example" if report.get("demo") else "Harbor trajectory evidence"]
    for trial in report["trials"]:
        name = ascii(trial.get("example", trial["trial"]))
        lines.append(f"{name}   saved reward {trial['reward']}   matched read references {trial['messages']['matched']}")
        for seat, data in trial["seats"].items():
            lines.append(f"  {ascii(seat)}   {_line(data)}")
        if trial.get("invalid_reward_flag"):
            lines.append("  Invalid reward_valid flag. The saved reward is excluded from positive totals.")
        if "team_falsify" in trial:
            lines.append(_review_line(trial["team_falsify"]))
        if "timing" in trial:
            lines.append(_timing(trial["timing"]))
            lines.extend(_pair_text(trial["timing"]))
        if "task_links" in trial:
            lines.extend(task_links.text(trial["task_links"]))
    if "review_limitation" in report:
        lines.append(report["review_limitation"])
    if "timing" in report:
        aggregate = report["timing"]
        if len(report["trials"]) != 1 or report["problems"]:
            lines.append(f"Receipt timing across {aggregate['observed_trials']} trials   "
                         f"unknown sources {aggregate['unknown_sources']}")
            if aggregate["observed_trials"]:
                lines.append(_timing(aggregate))
                gap = aggregate["without_receipt_at_last_push"]
                lines.append(f"No receipt by the last push   {gap['sends']} messages in {gap['trials']} trials"
                             f"   {gap['positive_sends']} in {gap['positive_trials']} trials with positive rewards")
        if "pairs" in aggregate:
            lines.extend(_pair_totals(aggregate["pairs"]))
        lines.append(receipt_timing.LIMIT)
    if "task_links" in report:
        lines.extend(task_links.totals(report["task_links"]))
    lines.append(f"Inspect {report['flagged']} trials, including {report['flagged_positive']} with positive rewards.")
    lines.append(f"Unreadable or unfinished trials {report['problems']}. Saved scores are unchanged.")
    return "\n".join([*lines, LIMIT])


def run(args: argparse.Namespace) -> int:
    pairs = args.pair_timing or args.task_links
    if bool(args.path) == args.demo:
        raise ValueError("choose a job, trial, trajectory file or --demo")
    if args.by_session:
        if args.demo or args.timing or pairs:
            raise ValueError("--by-session is for a single ATIF v2 file without timing options")
        report = _sessions(args.path, args.subagents)
        print(json.dumps(report, sort_keys=True, allow_nan=False) if args.json else _session_text(report))
        return int(args.strict and report["inspect"])
    if args.demo:
        from tidegauge._lineage_demo import write

        with TemporaryDirectory(prefix="lineage-") as raw:
            write(Path(raw), subagents=args.subagents)
            report = inspect(Path(raw), timing=args.timing, pairs=pairs, tasks=args.task_links, subagents=args.subagents)
            report["demo"] = True
            for trial in report["trials"]:
                reviewer = trial["seats"]["reviewer"]
                if args.subagents:
                    cancelled = reviewer["subagent_status"]["cancelled"]
                    trial["example"] = "cancelled helper" if cancelled else "cancelled candidate"
                else:
                    trial["example"] = "copied review" if reviewer["copied_steps"] else "fresh review"
    else:
        report = inspect(args.path, timing=args.timing, pairs=pairs, tasks=args.task_links, subagents=args.subagents)
    print(json.dumps(report, sort_keys=True, allow_nan=False) if args.json else _text(report))
    uncertain = (args.timing or pairs) and report["timing"]["status"] != "observed"
    if args.task_links and report["task_links"]["status"] != "observed":
        uncertain = True
    return int(args.strict and (report["inspect"] or uncertain))
