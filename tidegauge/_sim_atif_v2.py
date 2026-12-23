from __future__ import annotations

import io
import json
import random
from pathlib import Path
from typing import Any

from tidegauge import _lineage_demo as demo
from tidegauge import _sim_receipt_timing, health, load
from tidegauge import atif_v2 as v2
from tidegauge.atif import read_trajectory
from tidegauge.commands import context, lineage

SEEDS = (26121901, 26121902, 26121903)
Row = dict[str, Any]


def _raw(rows: list[Row]) -> bytes:
    return b"".join((json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n").encode() for r in rows)


def _doc(rows: list[Row]) -> v2.Document:
    return v2.read_stream(io.BytesIO(_raw(rows)))


def _branches(rng: random.Random, root: Path) -> None:
    original = demo.example("builder", False)
    root_step = original[-1]
    branches: list[Row] = []
    steps: list[Row] = [root_step]
    first = rng.randint(1, 2)
    for i, kind in enumerate(("subagent", "retry", "rewind", "candidate", "continuation")):
        key = f"child-{i}"
        delta = kind in ("retry", "rewind", "candidate")
        node = dict(agent={"name": key}, step_count=1, first_step_id=first if delta else 1,
                    parent_reason=kind, parent_trajectory_id="builder", parent_steps_excluded=delta)
        branches.append(dict(type="trajectory", trajectory_id=key, trajectory=node))
        item = dict(step_id=str(node["first_step_id"]), source="agent", metrics={"input_tokens": str(i + 1)})
        if kind == "continuation":
            item.update(original_trajectory_id="builder", original_trajectory_reason=kind)
        steps.append(dict(type="step", trajectory_id=key, step=item))
    rng.shuffle(branches)
    rng.shuffle(steps)
    expected: list[Row] = [*original[:2], *branches, *steps]
    doc = _doc(expected)
    info = doc.summary(root)
    assert info.subagents == 1 and info.agent_steps == 1 and info.n_steps == 6 and info.root_calls == 1
    assert len(info.calls) == 5 and info.total_prompt_tokens == 160 and info.total_completion_tokens is None
    assert len(doc.messages) == 1 and doc.nodes["child-4"].copies == 1
    expected.insert(1, {"type": "future"})
    expected[0]["meta"]["schema_version"] = "ATIF-v2.4"
    assert _doc(expected).unknown == 1


def _faults(rng: random.Random) -> None:
    rows = demo.example("builder", False)
    header, node, step = rows
    data = step["step"]
    tests = [
        _raw(rows)[:-5], _raw(rows + [node]), _raw([header, step, node]),
        _raw([header, node, node, step]), _raw([header, header, node, step]),
        _raw([header, node, {**step, "step": {**data, "step_id": True}}]),
        _raw([header, node, {**step, "step": {**data, "step_id": "3"}}]),
        _raw([header, node, {**step, "step": {**data, "actions": []}}]),
        _raw([header, node, {**step, "step": {**data, "metrics": {"input_tokens": -1}}}]),
        _raw([header, node, {**step, "step": {**data, "actions": [{"action_id": "a1"}]}}]),
        _raw([header, {**node, "trajectory": {**node["trajectory"], "parent_steps_excluded": True}}, step]),
        _raw([header, {**node, "trajectory": {**node["trajectory"], "step_count": 2}}, step]),
        _raw([header, {**node, "trajectory": {**node["trajectory"], "parent_trajectory_id": "builder"}}, step]),
        _raw(rows).replace(b'"step_id":1', b'"step_id":2,"step_id":1'),
        _raw(rows).replace(b'"trajectories"', b'"events"'),
    ]
    for status in (None, "", False, 1, {}, []):
        tests.append(_raw([header, {**node, "trajectory": {**node["trajectory"], "status": status}}, step]))
    rng.shuffle(tests)
    for raw in tests:
        try:
            v2.read_stream(io.BytesIO(raw))
        except v2.Invalid:
            continue
        raise AssertionError("invalid v2 stream accepted")


def _pair(rng: random.Random) -> None:
    variants = ["good", "stale", "forward", "rejected", "duplicate", "delegate", "redacted", "wrong_id", "no_target"]
    rng.shuffle(variants)
    for fault in variants:
        a, b = demo.example("builder", False), demo.example("reviewer", fault == "stale")
        step = a[-1]["step"]
        act = step["actions"][0]
        msg = act["canonical"]["message_send"]
        if fault == "forward":
            msg["sender"] = {"name": "other"}
        if fault == "rejected":
            act["approval"] = {"decision": "rejected", "authority": "policy"}
        if fault == "duplicate":
            step["actions"].append({**act, "action_id": "a2"})
        if fault == "delegate":
            step["agent_name"] = "other"
        if fault == "redacted":
            step["modified_fields"] = {"actions": {"redacted": True}}
        if fault == "wrong_id":
            msg["message_id"] = "previous"
        if fault == "no_target":
            del msg["recipients"]
        data = lineage._links({"a": _doc(a), "b": _doc(b)})
        assert data["matched"] == int(fault == "good"), (fault, data)
        assert data["references"] == data["unmatched_references"] + 2 * data["matched"]


def _multicast(rng: random.Random) -> None:
    faults = ["normal", "poll", "stale", "outsider", "failed", "collision", "duplicate", "unresolved", "wrong"]
    rng.shuffle(faults)
    for fault in faults:
        a = demo.example("builder", False)
        send = a[-1]["step"]["actions"][0]["canonical"]["message_send"]
        send["recipients"].append({"trajectory_id": "tester"})
        docs = {"builder": _doc(a)}
        if fault == "collision":
            extra = demo.example("builder", False)
            for row in extra[1:]:
                row["trajectory_id"] = "another"
            docs["another"] = _doc(extra)
        names = ["reviewer", "tester"] + (["other"] if fault == "outsider" else [])
        rng.shuffle(names)
        for name in names:
            records = demo.example("reviewer", name == "tester" and fault == "stale")
            for row in records[1:]:
                row["trajectory_id"] = name
            step = records[-1]["step"]
            act = step["actions"][0]
            read = act["canonical"]["message_read"]
            if name == "tester":
                if fault == "poll":
                    step["actions"].append({**act, "action_id": "a2"})
                if fault == "failed":
                    act["errored"] = True
                if fault == "unresolved":
                    read["senders"] = [{"name": "other"}]
                if fault == "wrong":
                    read["senders"] = [{"trajectory_id": "another"}]
            docs[name] = _doc(records)
        if fault == "duplicate":
            docs["second"] = docs["tester"]
        data = lineage._links(docs)
        readers = [] if fault == "collision" else ["reviewer"]
        if fault in ("normal", "poll", "outsider"):
            readers.append("tester")
        assert data["matched"] == len(readers) and data["matched_sends"] == int(bool(readers))
        assert data["seat_pairs"] == [dict(sender="builder", reader=name, count=1) for name in readers]
        assert data["references"] == data["unmatched_references"] + data["matched_references"]
        assert data["matched_references"] == len(readers) + int(bool(readers))


def _canonical_batch(rng: random.Random) -> None:
    variants = ["match", "outer_failure", "name_only", "mixed_senders", "collision", "absent", "spoof", "duplicate"]
    rng.shuffle(variants)
    for case in variants:
        a, b = demo.example("builder", False), demo.example("reviewer", False)
        send, read = (rows[-1]["step"]["actions"][0] for rows in (a, b))
        source = send["canonical"]["message_send"]
        sink = read["canonical"]["message_read"]
        if case == "outer_failure":
            send["errored"] = True
        if case == "name_only":
            source["sender"] = {"name": "builder"}
        if case == "absent":
            del sink["senders"]
        if case == "mixed_senders":
            sink["senders"].append({"name": "third"})
            sink["message_ids"].append("change-13")
        if case == "spoof":
            source["sender"] = {"trajectory_id": "someone"}
        for act in (send, read):
            value = act["canonical"]
            children = [value]
            if case == "duplicate" and act is send:
                children.append(value)
            for _ in range(rng.randint(1, 5)):
                children = [{"type": "multi", "multi": {"actions": children}}]
            act["canonical"] = children[0]
        docs = {"a": _doc(a), "b": _doc(b)}
        if case == "collision":
            other = demo.example("builder", False)
            for row in other[1:]:
                row["trajectory_id"] = "third"
            docs["third"] = _doc(other)
        result = lineage._links(docs)
        assert result["matched"] == int(case == "match")
        assert result["references"] == 2 + int(case in ("collision", "mixed_senders", "duplicate"))
        assert result["matched_references"] + result["unmatched_references"] == result["references"]
    wide = demo.example("reviewer", False)
    item = wide[-1]["step"]["actions"][0]
    item["canonical"] = {"type": "multi", "multi": {"actions": [item["canonical"]] * 4096}}
    try:
        _doc(wide)
    except v2.Invalid as exc:
        assert str(exc) == "too many canonical actions"
    else:
        raise AssertionError("excessive canonical actions")


def _files(root: Path) -> None:
    demo.write(root)
    out = lineage.inspect(root)
    assert len(out["trials"]) == 2 and out["flagged_positive"] == out["flagged"] == 1
    assert sorted(r["messages"]["matched"] for r in out["trials"]) == [0, 1]
    assert all(row["reward"] == 1.0 and len(row["seats"]) == 2 for row in out["trials"])
    assert "change-12" not in json.dumps(out)
    base = root / "control/patch-review__001/seats/builder"
    agent = base / "agent"
    (agent / v2.V1).write_text('{"schema_version":"ATIF-v1.8","steps":[]}', encoding="utf-8")
    trace = read_trajectory(base)
    assert trace and len(trace.calls) == 1 and trace.path.name == v2.NATIVE
    rows = demo.example("builder", False)
    rows[0]["meta"]["extensions"] = {"com.harborframework.harbor": {"converted_from": "ATIF-v1.8"}}
    (agent / v2.NATIVE).write_bytes(_raw(rows))
    assert lineage.inspect(agent / v2.NATIVE)["document"]["converted_from"] == "ATIF-v1.8"
    (agent / v2.NATIVE).write_bytes(_raw(rows)[:-5])
    trace = read_trajectory(base)
    assert trace and trace.problem
    (agent / v2.NATIVE).unlink()
    trace = read_trajectory(base)
    assert trace and trace.schema_version == "ATIF-v1.8"
    (agent / v2.V1).unlink()
    (agent / v2.EVENTS).write_text('{"type":"event"}\n', encoding="utf-8")
    trace = read_trajectory(base)
    assert trace and trace.problem and not trace.calls


def _timeout(rng: random.Random, root: Path) -> None:
    bounds = dict(started_at="2026-12-18T00:00:00Z", finished_at="2026-12-18T00:10:00Z")
    request = dict(n_input_tokens=10, metadata=dict(api_request_times_msec=[1]))
    result = dict(config={"participants": [{"seat": "lead"}, {"seat": "peer"}]},
                  seat_results=[dict(seat="lead", agent_execution=bounds, agent_result=request,
                                     exception_info={"exception_type": "AgentTimeoutError"}),
                                dict(seat="peer", agent_execution=bounds, agent_result=request)],
                  verifier_result={"reward": 1.0}, agent_execution=bounds)
    folder = root / "seats/lead/agent"
    folder.mkdir(parents=True)
    (root / "seats/peer/agent").mkdir(parents=True)
    variants = ["own", "child", "delegate", "missing", "rejected", "copied"]
    rng.shuffle(variants)
    for actor in variants:
        rows = demo.example("reviewer", actor == "copied")
        late = dict(step_id=1, source="agent", end_time="2026-12-18T00:09:59Z", metrics=dict(input_tokens=34))
        if actor == "child":
            child = dict(parent_trajectory_id="reviewer", parent_reason="subagent", agent=dict(name="child"))
            rows += [dict(type="trajectory", trajectory_id="child", trajectory=child),
                     dict(type="step", trajectory_id="child", step=late)]
        if actor == "own":
            rows[2]["step"].update(late)
        if actor == "delegate":
            rows[2]["step"].update(late, agent_name="helper")
        if actor == "rejected":
            rows[2]["step"]["actions"][0].update(approval={"decision": "rejected", "authority": "policy"})
        (folder / v2.NATIVE).write_bytes(_raw(rows))
        trial = load.parse_trial(root, result)
        seat = trial.seat_runs[0]
        assert seat.calls == 1 and trial.reward == 1.0 and trial.valid
        assert health.silence(seat, trial) == (1 if actor == "own" else 600)
        assert health.unmeasured(trial) == (actor != "own")
        if actor == "rejected":
            assert not _doc(rows).summary(folder).marked_complete


def _accounting(rng: random.Random, root: Path) -> None:
    root.mkdir()
    trial = load.parse_trial(root, {"trial_name": "meter", "task_name": "one", "verifier_result": {"reward": 1.0}})
    rows = demo.example("builder", False)
    rows[1].update(session_id="same")
    rows[1]["trajectory"].update(step_count=2)
    rows[-1]["step"]["metrics"].update(cost_usd=0.25, cache_read_tokens=0, output_tokens=50)
    second = dict(source="agent", step_id=2, metrics=dict(cost_usd=0.50, output_tokens=50, input_tokens=2000))
    rows.append(dict(type="step", trajectory_id="builder", step=second))
    before = _doc(rows).summary(root / "first")
    base = context.trial_report(trial, [before])
    assert base["calls"] == 2 and base["cost_usd"] == 0.75 and base["cached_tokens"] is None
    variants = ["incomplete", "aggregate", "overlap", "interleaved", "zero", "partial"]
    rng.shuffle(variants)
    for key in variants:
        data = json.loads(json.dumps(rows))
        step = data[-1]["step"]
        if key == "incomplete":
            del step["metrics"]["input_tokens"]
        if key == "aggregate":
            step["extensions"] = {"com.harborframework.v1": {"llm_call_count": 3}}
        if key == "interleaved":
            child = dict(agent={"name": "worker"}, parent_trajectory_id="builder", parent_reason="subagent")
            data.insert(2, dict(type="trajectory", session_id="same", trajectory_id="worker", trajectory=child))
            item = dict(step_id=1, source="agent", metrics=dict(input_tokens=150, cost_usd=0))
            data.insert(-1, dict(type="step", trajectory_id="worker", step=item))
        if key == "zero":
            for record in data[2:]:
                record["step"]["metrics"]["cost_usd"] = 0
        if key == "partial":
            del step["metrics"]["cost_usd"]
        run = _doc(data).summary(root / "second")
        row = context.trial_report(trial, [run] + ([before] if key == "overlap" else []))
        if key == "overlap":
            assert row["trajectory"] == "overlapping-trajectories" and "input_tokens" not in row
        if key == "interleaved":
            assert row["fresh_tokens"] == base["fresh_tokens"] + 150 and row["context_drops"] == 0
        if key in ("incomplete", "aggregate"):
            assert row["trajectory"] == key + "-call-metrics" and "peak_context" not in row
            assert row["output_tokens"] == 100 and row["cost_usd"] == 0.75
        if key == "zero":
            assert row["cost_usd"] == context.arm_report("nocost", [row])["cost_per_pass"] == 0.0
        if key == "partial":
            assert context.arm_report("partial", [base, row])["cost_per_pass"] is None


def _alias_trial(root: Path, shared: str) -> Row:
    seats = ("lead", "worker")
    agents: Row = {}
    info = {seat: dict(name=seat, version="1.0", model_info={"name": "m"}) for seat in seats}
    for index, label in enumerate(("first", "second", "third")):
        subject = shared if shared and index == 2 else label
        relative = f"agent/{subject}/trajectory.atif.jsonl"
        seat = seats[int(index == 2)]
        if subject == label:
            rows = demo.example("builder", False)
            rows[-1]["step"]["metrics"].update(cost_usd=0.25 * (index + 1), input_tokens=(index + 1) * 1000)
            file = root / relative
            file.parent.mkdir(parents=True)
            file.write_bytes(_raw(rows))
        agents[label] = dict(agent_id=seat, trajectory_path=relative, status="finished", mode="agent", info=info[seat])
    result = dict(trial_name="one", task_name="alias", verifier_result={"rewards": {"reward": 1.0}},
                  system_result=dict(agents=agents, ended_by="lead"),
                  system_info=dict(name="team", entry="lead", version="1.0", agents=info))
    (root / "result.json").write_text(json.dumps(result), encoding="utf-8")
    trial = load.parse_trial(root, result)
    assert trial.seats == seats and trial.valid
    return context.trial_report(trial, context.read_trial(trial))


def _agent_system(rng: random.Random, root: Path) -> None:
    aliases = ["", "first", "second"]
    rng.shuffle(aliases)
    for label in aliases:
        row = _alias_trial(root / (label or "distinct"), label)
        assert row["passed"]
        if label:
            assert row["trajectory"] == "overlapping-trajectories"
            assert "input_tokens" not in row and "cost_usd" not in row
        else:
            assert row["trajectory"] == "usable" and row["input_tokens"] == 6000 and row["cost_usd"] == 1.5


def _native_exports(rng: random.Random, root: Path) -> None:
    demo.write(root)
    path = root / "control/patch-review__001"
    file = path / "result.json"
    original = file.read_bytes()
    log = path / "seats/reviewer/agent" / v2.NATIVE
    rows = demo.example("reviewer", False)
    child = dict(agent={"name": "helper"}, parent_trajectory_id="reviewer", parent_reason="subagent")
    step = dict(step_id=1, source="agent", metrics={"input_tokens": 50, "output_tokens": 5})
    rows.extend([dict(type="trajectory", trajectory_id="helper", trajectory=child),
                 dict(type="step", trajectory_id="helper", step=step)])
    legacy = dict(source="agent", metrics=dict(prompt_tokens=250, completion_tokens=28))
    log.with_name(v2.V1).write_bytes(_raw([dict(schema_version="ATIF-v1.8", steps=[legacy])]))
    cases = ["partial", "complete", "legacy", "null", "filtered", "overlap", "unknown", "malformed"]
    rng.shuffle(cases)
    control = path / "seats/builder/agent" / v2.NATIVE
    statuses: Row = dict(partial="written_partial", complete="written", filtered="filtered", null=None,
                         overlap="written_partial", unknown="private-status", malformed=["private-status"])
    for kind in cases:
        result = json.loads(original)
        reviewer = result["seat_results"][1]
        result["config"]["participants"][1]["native_atif_v2"] = True
        if kind in statuses:
            reviewer["native_atif_v2"] = statuses[kind]
        rng.shuffle(result["seat_results"])
        file.write_bytes(_raw([result]))
        log.write_bytes(control.read_bytes() if kind == "overlap" else _raw(rows))
        if kind == "filtered":
            log.unlink()
        report = lineage.inspect(path)
        view = report["trials"][0]
        seat = view["seats"]["reviewer"]
        trial = load.parse_trial(path, result)
        found = context.read_trial(trial)
        row = context.trial_report(trial, found)
        assert view["reward_valid"] and view["reward"] == 1 and row["passed"]
        assert ("duplicate_trace" in view["seats"]["builder"]["flags"]) == (kind == "overlap")
        assert trial.tokens_in == 300
        assert "private-status" not in json.dumps([report, row])
        assert ("ATIF v2 filtered" in lineage._line(seat)) == (kind == "filtered")
        assert ("child calls may be missing" in lineage._line(seat)) == (kind in ("partial", "overlap"))
        if kind in ("legacy", "null"):
            assert "native_atif_v2" not in row and "native_atif_v2" not in seat
        if kind in ("legacy", "null", "complete", "filtered"):
            assert seat["flags"] == (["v1_only"] if kind == "filtered" else [])
            assert seat.get("native_atif_v2") == statuses.get(kind)
            assert row["trajectory"] == "usable" and row["input_tokens"] == (400 if kind == "filtered" else 350)
            continue
        partial = kind in ("partial", "overlap")
        flag = "partial_export" if partial else "invalid_export_status"
        state = "partial-atif-export" if partial else "invalid-atif-status"
        assert flag in seat["flags"] and report["flagged_positive"] == 1
        assert seat["native_atif_v2"] == ("written_partial" if partial else "invalid")
        assert row["seats"]["reviewer"] == state and row["seats"]["builder"] == "usable"
        assert row["trajectory"] == ("ambiguous-trajectories" if kind == "overlap" else state)
        assert not {"input_tokens", "output_tokens", "cost_usd", "calls"}.intersection(row)
        assert row["recorded_cost_usd"] == 0 and context.arm_report("one", [row])["usable"] == 0
        assert any(f.code == row["trajectory"] for f in context.check_trajectories("one", [(trial, found)]))
        if kind == "partial":
            assert seat["subagents"] == 1 and seat["metered_records"] == 2
            assert view["messages"]["matched"] == 1 and not lineage.inspect(log)["inspect"]


def _sessions(rng: random.Random, root: Path) -> None:
    root.mkdir()
    trial = load.parse_trial(root, {"trial_name": "workers", "task_name": "same", "verifier_result": {"reward": 1.0}})
    cases = ["same", "embedded", "separate", "unscoped", "different", "independent", "duplicate"]
    rng.shuffle(cases)
    for case in cases:
        parent, worker = demo.example("builder", False), demo.example("reviewer", False)
        parent[1]["session_id"] = "one"
        child = json.loads(json.dumps(worker[1:]))
        if case not in ("embedded", "unscoped"):
            child[0]["session_id"] = "one"
        if case not in ("separate", "unscoped"):
            worker[1]["session_id"] = "two" if case == "different" else "one"
        if case != "independent":
            child[0]["trajectory"].update(parent_trajectory_id="builder", parent_reason="subagent")
            parent.extend(child)
        if case == "duplicate":
            parent = worker = demo.example("reviewer", False)
        docs = [_doc(parent), _doc(worker)]
        runs = [doc.summary(root / str(i)) for i, doc in enumerate(docs)]
        rng.shuffle(runs)
        row = context.trial_report(trial, runs)
        if case in ("independent", "different"):
            assert row["trajectory"] == "usable" and row["input_tokens"] == (300 if case == "independent" else 450)
        else:
            status = "overlapping-trajectories" if case == "same" else "ambiguous-trajectories"
            assert row["trajectory"] == status and "input_tokens" not in row and "cost_usd" not in row
        assert row["passed"] and context.trial_report(trial, runs[::-1])["trajectory"] == row["trajectory"]


def _lifecycle(rng: random.Random, root: Path) -> None:
    demo.write(root)
    trial = root / "control/patch-review__001"
    path = trial / "seats/reviewer/agent" / v2.NATIVE
    cases = [
        ("cancelled", None, "cancelled"), ("completed", None, "completed"), ("tools", None, "running"),
        ("max_tokens", None, "failed"), ("timed_out", None, "failed"), ("refused", None, "failed"),
        ("errored", None, "failed"), ("context_limit", None, "context_limit"), (None, None, "running"),
        ("completed", "max_steps", "max_steps"), ("completed", "context_limit", "context_limit"),
        ("completed", "failed", "failed"), ("completed", "cancelled", "cancelled"),
        ("cancelled", "completed", "completed"), ("future", None, "running"), ("user", None, "running"),
    ]
    rng.shuffle(cases)
    for stop, declared, expected in cases:
        meta, node, turn = demo.example("reviewer", False)
        trace = node["trajectory"]
        trace.pop("status")
        if declared is not None:
            trace["status"] = declared
        trace["step_count"] = 2
        earlier = dict(type="step", trajectory_id="reviewer", step=dict(step_id=1, source="agent", stop_reason="cancelled"))
        step = turn["step"]
        step["step_id"] = 2
        step["actions"].append(dict(action_id="close", name="mark_task_complete"))
        if stop == "user":
            turn["step"] = dict(step_id=2, source="user")
        elif stop is not None:
            step["stop_reason"] = stop
        child = dict(agent=dict(name="helper"), parent_trajectory_id="reviewer", parent_reason="subagent")
        rows = [meta, node, earlier, turn]
        offset = rng.randint(2, 4)
        rows[offset:offset] = [dict(type="trajectory", trajectory_id="helper", trajectory=child),
                               dict(type="step", trajectory_id="helper", step=earlier["step"])]
        path.write_bytes(_raw(rows))
        doc = v2.read_document(path)
        assert doc.nodes["reviewer"].status == expected and doc.nodes["helper"].status == "cancelled"
        report = lineage.inspect(trial)
        result = report["trials"][0]
        seat = result["seats"]["reviewer"]
        interrupted = expected in ("cancelled", "failed", "max_steps", "context_limit")
        assert result["reward"] == 1.0 and report["flagged_positive"] == int(interrupted)
        assert seat["flags"] == (["interrupted"] if interrupted else [])
        assert seat["cancelled"] == 1 + int(expected == "cancelled")
        assert seat["limited_roots"] == int(expected in ("max_steps", "context_limit"))
        usable = stop in (None, "tools", "completed", "future")
        assert result["messages"]["matched"] == int(usable)
        assert doc.summary(path).marked_complete == (usable and not interrupted)


def _delegation(rng: random.Random, root: Path) -> None:
    demo.write(root, subagents=True)
    pair = lineage.inspect(root)
    focused = lineage.inspect(root, subagents=True)
    assert len(pair["trials"]) == 2 and pair["flagged"] == 0 and focused["flagged_positive"] == 1
    left, right = (dict(item["seats"]["reviewer"]) for item in pair["trials"])
    assert left.pop("sha256") != right.pop("sha256") and left == right and left["cancelled"] == 1
    assert all(item["messages"]["matched"] == 1 for item in focused["trials"])
    trial = root / "control/patch-review__001"
    path = trial / "seats/reviewer/agent" / v2.NATIVE
    source = [row for row in map(json.loads, path.read_text().splitlines()) if row.get("trajectory_id") != "helper"]
    cases = [("subagent", state, group) for state, group in (
        ("cancelled", "cancelled"), ("completed", "completed"), ("failed", "failed"),
        ("max_steps", "limited"), ("context_limit", "limited"), ("running", "unresolved"),
        ("future", "unresolved"), (None, "failed"),
    )]
    cases.extend((kind, "cancelled", "") for kind in ("retry", "candidate", "rewind", "fork"))
    rng.shuffle(cases)
    for reason, status, group in cases:
        rows = source + [demo._branch("alternate", "helper", reason, status or "running")]
        if status is None:
            child = rows[-1]["trajectory"]
            child.pop("status")
            child["step_count"] = 1
            detail = dict(step_id=1, source="agent", stop_reason="timed_out")
            rows.append(dict(type="step", trajectory_id="helper", step=detail))
        if rng.getrandbits(1):
            rows.append(demo._branch("helper", "nested", "retry", "cancelled"))
        path.write_bytes(_raw(rows))
        plain = lineage.inspect(trial)
        assert not plain["inspect"] and "subagent_status" not in plain["trials"][0]["seats"]["reviewer"]
        report = lineage.inspect(trial, subagents=True)
        saved = report["trials"][0]
        assert saved["messages"] == plain["trials"][0]["messages"] and saved["reward"] == 1.0
        seat = saved["seats"]["reviewer"]
        direct = lineage.inspect(path, subagents=True)["document"]
        counts = seat["subagent_status"]
        assert counts == direct["subagent_status"] and sum(counts.values()) == int(bool(group))
        assert not group or counts[group] == 1
        flag = "unresolved_subagent" if group == "unresolved" else "interrupted_subagent"
        if group == "completed":
            flag = "subagent_completion_without_activity"
        expected = [flag] if group else []
        assert seat["flags"] == direct["flags"] == expected
        assert report["flagged_positive"] == int(bool(expected))
        assert not expected or flag in lineage._text(report)
    child = demo._branch("alternate", "helper", "subagent", "completed")
    child["trajectory"].update(status=False, step_count=1)
    complete = dict(type="step", trajectory_id="helper", step=dict(step_id=1, source="agent", stop_reason="completed"))
    path.write_bytes(_raw([*source, child, complete]))
    bad = lineage.inspect(trial, subagents=True)["trials"][0]
    assert bad["reward"] == 1 and bad["seats"]["reviewer"]["flags"] == ["unavailable"]
    assert bad["seats"]["reviewer"]["problem"] == "invalid trajectory status"


def _helper_evidence(rng: random.Random, root: Path) -> None:
    demo.write(root, subagents=True)
    trial = root / "control/patch-review__001"
    path = trial / "seats/reviewer/agent" / v2.NATIVE
    source = [json.loads(line) for line in path.read_text().splitlines()]
    own = dict(source="agent", stop_reason="completed")
    copy = dict(own, original_trajectory_id="helper", original_trajectory_reason="subagent")
    cases = [([], 1), ([copy], 1), ([dict(own, agent_name="other")], 1),
             ([dict(source="user")], 1), ([own], 0), ([copy, own], 0)]
    rng.shuffle(cases)
    for turns, inactive in cases:
        node = demo._branch("helper", "nested", "subagent", "completed")
        node["trajectory"]["step_count"] = len(turns)
        if copy in turns:
            node["trajectory"].pop("status")
        rows = [*source, node]
        for number, turn in enumerate(turns, 1):
            rows.append(dict(type="step", trajectory_id="nested", step=dict(step_id=number, **turn)))
        path.write_bytes(_raw(rows))
        plain = lineage.inspect(trial)
        assert not plain["inspect"]
        assert "completed_subagents_without_own_steps" not in plain["trials"][0]["seats"]["reviewer"]
        report = lineage.inspect(trial, subagents=True)
        saved = report["trials"][0]
        seat = saved["seats"]["reviewer"]
        direct = lineage.inspect(path, subagents=True)["document"]
        field = "completed_subagents_without_own_steps"
        assert seat[field] == direct[field] == inactive
        assert seat["subagent_status"]["completed"] == 2
        expected = ["subagent_completion_without_activity"] if inactive else []
        assert seat["flags"] == direct["flags"] == expected
        assert saved["reward"] == 1 and report["flagged_positive"] == int(bool(expected))
        assert saved["messages"] == plain["trials"][0]["messages"]
        assert ("completed without own agent steps 1" in lineage._text(report)) == bool(inactive)


def run_checks(seed: int, root: Path) -> None:
    rng = random.Random(seed)
    _branches(rng, root)
    _faults(rng)
    _pair(rng)
    _multicast(rng)
    _canonical_batch(rng)
    _files(root / "v2")
    _timeout(rng, root / "deadline")
    _accounting(rng, root / "accounting")
    _agent_system(rng, root / "aliases")
    _sessions(rng, root / "sessions")
    _lifecycle(rng, root / "lifecycle")
    _delegation(random.Random(seed), root / "delegation")
    _helper_evidence(random.Random(seed), root / "helper-evidence")
    _sim_receipt_timing.run_checks(rng, root / "receipt-timing")
    _native_exports(rng, root / "native-exports")
