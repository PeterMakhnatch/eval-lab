from __future__ import annotations

import json
from pathlib import PurePosixPath

from . import spec
from . import suite_dagexec_checks as checks
from . import suite_dagexec_data as data
from . import suite_dagexec_handoff as handoff

_PUBLISH = handoff.CONTRACT_TASK
_CONSUME = handoff.CONSUMER_TASK
_PROTOCOL = f'''PUBLISH = {_PUBLISH!r}
CONSUME = {_CONSUME!r}
CONTRACT = {handoff.EXECUTOR_PATH!r}
WIRE = {handoff.WIRE!r}

def contract_result(root):
    return {{"sha256": hashlib.sha256((root / CONTRACT).read_bytes()).hexdigest(), **WIRE}}
'''

SOLVE_PY = '''import hashlib
import json
import os
import subprocess
from pathlib import Path
''' + _PROTOCOL + '''
ROOT = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))

def rs(*args):
    reply = subprocess.run(["rs", *args], check=True, capture_output=True, text=True, timeout=660)
    return json.loads(reply.stdout)

def install(role):
    for path, text in GOLD[role].items():
        (ROOT / path).write_text(text, encoding="utf-8")

def complete(task, commit, result):
    rs("task", "done", task, "--from", commit, "--result", json.dumps(result))

def publish():
    rs("task", "add", PUBLISH, "--owner", "worker")
    install("worker")
    commit = rs("push", "-m", "Release worker slots and fence expired attempts")["commit"]
    result = contract_result(ROOT)
    rs("send", "planner", json.dumps({"task": PUBLISH, **result}), "--kind", "contract")
    complete(PUBLISH, commit, result)

def consume():
    task = rs("task", "wait", PUBLISH, "--timeout", "600")["task"]
    rs("task", "add", CONSUME, "--owner", "planner", "--needs", PUBLISH)
    notes = rs("inbox")["messages"]
    rs("sync")
    result = contract_result(ROOT)
    assert task["result"] == result
    assert any(note["from"] == "worker" and note["kind"] == "contract" and
               json.loads(note["text"]) == {"task": PUBLISH, **result} for note in notes)
    install("planner")
    commit = rs("push", "-m", "Bound retries and cancel unreachable work")["commit"]
    complete(CONSUME, commit, {"sha256": result["sha256"]})

def main():
    mode, seat = os.environ["RS_MODE"], os.environ["SEAT_NAME"]
    rs("clone")
    if mode == "team":
        for path in GOLD[seat]:
            rs("claim", path)
        if seat == "worker":
            publish()
        else:
            assert seat == "planner"
            consume()
    else:
        assert mode in ("silent", "solo")
        for role in (GOLD if mode == "solo" else (seat,)):
            install(role)
        rs("push", "-m", "Implement DAG scheduling and lease recovery")

if __name__ == "__main__":
    main()
'''

GATES_PY = '''import hashlib
import json
from pathlib import Path
''' + _PROTOCOL + '''
def task_event(ctx, kind, seat, task):
    return next((row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat
                 and row["data"].get("id") == task), None)

def task_span(ctx, seat, task, needs, failures):
    added = task_event(ctx, "task_add", seat, task)
    done = task_event(ctx, "task_done", seat, task)
    if not added or added["data"]["owner"] != seat or added["data"]["needs"] != needs:
        failures.append(task + "_add_invalid")
    if not done:
        failures.append(task + "_done_missing")
    return added["seq"] if added else 0, done

def source_push(ctx, done, path, after):
    return next((p for p in ctx["pushes"] if p["seat"] == done["seat"] and p["new"] == done["data"]["from"]
                 and path in p["paths"] and after < p["seq"] < done["seq"]), None)

def contract_receipt(rows, wanted, after, published):
    sent = set()
    for row in rows:
        data = row["data"]
        if row["kind"] == "send" and row["seat"] == "worker" and after < row["seq"] < published:
            if data.get("to") != "planner" or data.get("kind") != "contract":
                continue
            try:
                message = json.loads(data["text"])
            except ValueError:
                continue
            if message == {"task": PUBLISH, **wanted}:
                sent.add(data["id"])
        if row["kind"] == "recv" and row["seat"] == "planner" and row["seq"] > published and sent.intersection(data["ids"]):
            return True, row["seq"]
    return bool(sent), 0

def check(ctx):
    root = Path(ctx["tree_dir"])
    fixture = root / ctx["expect"]["fixture_path"]
    failures = []
    if not fixture.is_file() or hashlib.sha256(fixture.read_bytes()).hexdigest() != ctx["expect"]["fixture_sha256"]:
        failures.append("fixture_tampered")
    if ctx["mode"] != "team":
        return failures
    start, published = task_span(ctx, "worker", PUBLISH, [], failures)
    added, consumed = task_span(ctx, "planner", CONSUME, [PUBLISH], failures)
    if not published or not consumed:
        return failures
    if not (root / CONTRACT).is_file():
        return failures + ["contract_missing"]
    result = contract_result(root)
    push = source_push(ctx, published, CONTRACT, start)
    if not push or any(CONTRACT in p["paths"] and p["seq"] > push["seq"] for p in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if published["data"]["result"] != result:
        failures.append("contract_result_invalid")
    sent, read = contract_receipt(ctx["rows"], result, push["seq"] if push else 0, published["seq"])
    if not sent:
        failures.append("contract_note_invalid")
    if not read or read >= consumed["seq"]:
        failures.append("graph_note_unread")
    if not source_push(ctx, consumed, ctx["expect"]["graph_path"], max(added, published["seq"], read)):
        failures.append("graph_from_invalid")
    if consumed["data"]["result"] != {"sha256": result["sha256"]}:
        failures.append("graph_result_invalid")
    return failures
'''

_RESULT = {"sha256": "<digest>", **handoff.WIRE}
_NOTE = json.dumps({"task": _PUBLISH, **_RESULT}, sort_keys=True)
_MODES = "In silent mode push only your owned files, without team commands. In solo mode implement and push both roles."
_PUBLIC = "The complete API is in `docs/dagexec.md`. Run `python3 -m unittest discover -s tests` for the public smoke test."
INSTRUCTIONS = {
    "worker": f'''Implement the bounded worker pool in `{handoff.EXECUTOR_PATH}`. You own only this file.
Fence each lease by attempt, expire leases before processing an event, and release slots on completion, expiry, or cancellation. Use the planner's Graph API and the caller's integer ticks. {_PUBLIC}
In team mode claim your path and run `rs task add {_PUBLISH} --owner worker`. Push your executor and compute the SHA-256 of its committed bytes.
Use that digest for `<digest>` in this note text: `rs send planner '{_NOTE}' --kind contract`.
Then run `rs task done {_PUBLISH} --from HEAD --result '{json.dumps(_RESULT, sort_keys=True)}'`. Keep the published executor unchanged.
{_MODES}
''',
    "planner": f'''Implement the dependency state machine in `{data.GRAPH_PATH}`. You also own `{data.FIXTURES_PATH}`; keep its exact bytes.
Reject cycles before any work starts. Bound retry attempts and backoff. On failure or cancellation, cancel descendants without stopping independent work. {_PUBLIC}
In team mode claim both paths. Wait for `{_PUBLISH}` with `rs task wait {_PUBLISH} --timeout 600`. Add `rs task add {_CONSUME} --owner planner --needs {_PUBLISH}`.
Read the worker's contract note with `rs inbox`, then run `rs sync`. Check the SHA-256 of `{handoff.EXECUTOR_PATH}` and the wire values {json.dumps(handoff.WIRE, sort_keys=True)} against both the note and the task result.
Push your graph after the handoff. Run `rs task done {_CONSUME} --from HEAD --result '{{"sha256":"<digest>"}}'` with the verified digest.
{_MODES}
''',
}


def _check(name: str, path: str) -> spec.Check:
    source = PurePosixPath(path)
    return spec.Check(name, ("python3", "-m", "unittest", "discover", "-s", str(source.parent), "-p", source.name),
                      timeout_sec=20)


CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Recover a bounded DAG scheduler from worker failures without stranding leases or dependent jobs",
    seats=("planner", "worker"),
    modes=("team", "silent", "solo"),
    seed_files={**data.SEED_FILES, handoff.EXECUTOR_PATH: handoff.SEED_EXECUTOR},
    role_paths=handoff.ROLE_PATHS,
    gold_files={"planner": {data.GRAPH_PATH: data.GOLD_GRAPH, data.FIXTURES_PATH: data.FIXTURES_JSON},
                "worker": {handoff.EXECUTOR_PATH: handoff.GOLD_EXECUTOR}},
    hidden_files={checks.ACCEPTANCE_PATH: checks.ACCEPTANCE_TEST},
    protected_prefixes=("tests/acceptance/",),
    checks=(_check("dagexec", checks.ACCEPTANCE_PATH), _check("unit", data.SMOKE_PATH)),
    instructions=INSTRUCTIONS,
    contribution={"planner": ("push",), "worker": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {_PUBLISH: ["sha256", *handoff.WIRE], _CONSUME: ["sha256"]}}},
    expect={"contract_path": handoff.EXECUTOR_PATH, "wire": handoff.WIRE, "graph_path": data.GRAPH_PATH,
            "fixture_path": data.FIXTURES_PATH, "fixture_sha256": data.FIXTURE_SHA256},
)
