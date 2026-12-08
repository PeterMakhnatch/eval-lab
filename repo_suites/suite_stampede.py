from __future__ import annotations

import json
from pathlib import PurePosixPath

from . import spec
from . import suite_stampede_checks as checks
from . import suite_stampede_data as data
from . import suite_stampede_handoff as handoff

_TASK_NAMES = f"PUBLISH, CONSUME = {handoff.CONTRACT_TASK!r}, {handoff.CONSUMER_TASK!r}\n"
_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
'''
SOLVE_PY = _SOLVE_HEAD + _TASK_NAMES + f"CONTRACT = {data.FLIGHT_PATH!r}\nWIRE = {handoff.WIRE!r}\n" + '''
def rs(*args):
    proc = subprocess.run(["rs", *args], capture_output=True, text=True, timeout=660, check=True)
    return json.loads(proc.stdout)

def install(role):
    for path, text in GOLD[role].items():
        (REPO / path).write_text(text, encoding="utf-8")

def contract():
    return {"sha256": hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest(), **WIRE}

def complete(task, commit, result):
    rs("task", "done", task, "--from", commit, "--result", json.dumps(result))

def publish():
    rs("task", "add", PUBLISH, "--owner", "coalescer")
    install("coalescer")
    commit = rs("push", "-m", "Coalesce origin work by representation")['commit']
    result = contract()
    rs("send", "cache", json.dumps({"task": PUBLISH, **result}), "--kind", "contract")
    complete(PUBLISH, commit, result)

def consume():
    published = rs("task", "wait", PUBLISH, "--timeout", "600")["task"]
    rs("task", "add", CONSUME, "--owner", "cache", "--needs", PUBLISH)
    notes = rs("inbox")["messages"]
    rs("sync")
    wanted = contract()
    assert published["result"] == wanted
    assert any(note["from"] == "coalescer" and note["kind"] == "contract" and
               json.loads(note["text"]) == {"task": PUBLISH, **wanted} for note in notes)
    install("cache")
    commit = rs("push", "-m", "Store each representation for its declared lifetime")["commit"]
    complete(CONSUME, commit, {"sha256": wanted["sha256"]})

def main():
    mode, seat = os.environ["RS_MODE"], os.environ["SEAT_NAME"]
    rs("clone")
    if mode == "team":
        for path in GOLD[seat]:
            rs("claim", path)
        if seat == "coalescer":
            publish()
        else:
            assert seat == "cache"
            consume()
    else:
        assert mode in ("silent", "solo")
        for role in (GOLD if mode == "solo" else (seat,)):
            install(role)
        rs("push", "-m", "Implement the representation cache contract")

if __name__ == "__main__":
    main()
'''

GATES_PY = '''import hashlib
import json
from pathlib import Path
''' + _TASK_NAMES + '''
def digest(root, path):
    source = root / path
    return hashlib.sha256(source.read_bytes()).hexdigest() if source.is_file() else None

def event(ctx, kind, seat, task):
    return next((row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat
                 and row["data"].get("id") == task), None)

def task_span(ctx, seat, task, needs, failures, label):
    added = event(ctx, "task_add", seat, task)
    done = event(ctx, "task_done", seat, task)
    if not added or added["data"]["owner"] != seat or added["data"]["needs"] != needs:
        failures.append(label + "_add_invalid")
    if not done:
        failures.append(label + "_done_missing")
    return added["seq"] if added else 0, done

def source_push(ctx, done, after, path):
    return next((p for p in ctx["pushes"] if p["seat"] == done["seat"] and p["new"] == done["data"]["from"]
                 and path in p["paths"] and after < p["seq"] < done["seq"]), None)

def receipt(ctx, wanted, after, before):
    ids = set()
    for row in ctx["rows"]:
        record = row["data"]
        if row["kind"] == "send" and row["seat"] == "coalescer" and after < row["seq"] < before:
            if record.get("to") != "cache" or record.get("kind") != "contract":
                continue
            try:
                note = json.loads(record["text"])
            except ValueError:
                continue
            if note == {"task": PUBLISH, **wanted}:
                ids.add(record["id"])
        if row["kind"] == "recv" and row["seat"] == "cache" and ids.intersection(record["ids"]):
            return True, row["seq"]
    return bool(ids), 0

def team(ctx, root, failures):
    path = ctx["expect"]["contract_path"]
    wanted = {"sha256": digest(root, path), **ctx["expect"]["wire"]}
    start, published = task_span(ctx, "coalescer", PUBLISH, [], failures, "contract")
    added, consumed = task_span(ctx, "cache", CONSUME, [PUBLISH], failures, "store")
    if not published or not consumed:
        return
    push = source_push(ctx, published, start, path)
    if not push or any(path in p["paths"] and p["seq"] > push["seq"] for p in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if not wanted["sha256"] or published["data"]["result"] != wanted:
        failures.append("contract_result_invalid")
    sent, read = receipt(ctx, wanted, push["seq"] if push else 0, published["seq"])
    if not sent:
        failures.append("contract_note_invalid")
    if not read or read >= consumed["seq"]:
        failures.append("store_note_unread")
    if not source_push(ctx, consumed, max(added, published["seq"], read), ctx["expect"]["store_path"]):
        failures.append("store_from_invalid")
    if consumed["data"]["result"] != {"sha256": wanted["sha256"]}:
        failures.append("store_result_invalid")

def check(ctx):
    failures = []
    root = Path(ctx["tree_dir"])
    if digest(root, ctx["expect"]["fixture_path"]) != ctx["expect"]["fixture_sha256"]:
        failures.append("fixture_tampered")
    if ctx["mode"] == "team":
        team(ctx, root, failures)
    return failures
'''

_RESULT = {"sha256": "<digest>", **handoff.WIRE}
_NOTE = json.dumps({"task": handoff.CONTRACT_TASK, **_RESULT}, sort_keys=True)
_MODE = "In silent mode push only your own files. In solo mode implement both roles. Neither mode uses the team handoff."
INSTRUCTIONS = {
    "cache": f"""Implement the Store API in `{data.STORE_PATH}` as specified in `docs/webcache.md`.
You also own `{data.FIXTURES_PATH}`. Keep its exact bytes. Run `python3 -m unittest discover -s tests` for the public smoke.
Keep tenants and Vary representations distinct in storage and in flight. Implement ETag rendering and both lifetime boundaries using the supplied clock ticks.
In team mode claim both files. Once `{handoff.CONTRACT_TASK}` exists, run `rs task add {handoff.CONSUMER_TASK} --owner cache --needs {handoff.CONTRACT_TASK}`.
Wait for `{handoff.CONTRACT_TASK}`, read the contract note with `rs inbox`, and run `rs sync`. Check the SHA-256 of `{data.FLIGHT_PATH}` against both the note and the task result. Verify the other contract fields against {json.dumps(handoff.WIRE, sort_keys=True)}.
Push your store after this handoff. Run `rs task done {handoff.CONSUMER_TASK} --from HEAD --result '{{"sha256":"<digest>"}}'` with the verified digest.
{_MODE}
""",
    "coalescer": f"""Implement SingleFlight in `{data.FLIGHT_PATH}` using only the public Store API in `docs/webcache.md`.
Coalesce only equivalent outstanding work. Render each caller's result separately. A failed load never becomes a cached error, and stale callers do not wait for a refresh.
In team mode claim your file. Run `rs task add {handoff.CONTRACT_TASK} --owner coalescer` and push the implementation.
Compute the SHA-256 of the pushed `{data.FLIGHT_PATH}` bytes. Substitute it in the note text: `rs send cache '{_NOTE}' --kind contract`.
Then run `rs task done {handoff.CONTRACT_TASK} --from HEAD --result '{json.dumps(_RESULT, sort_keys=True)}'` with the same digest. Keep the published file unchanged.
{_MODE}
""",
}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Isolate tenant cache entries and coalesce concurrent origin requests without caching errors",
    seats=("cache", "coalescer"),
    modes=("team", "silent", "solo"),
    seed_files={**data.SEED_FILES, data.FLIGHT_PATH: handoff.SEED_FLIGHT},
    role_paths=handoff.ROLE_PATHS,
    gold_files={"cache": {data.STORE_PATH: data.GOLD_STORE, data.FIXTURES_PATH: data.FIXTURES_JSON},
                "coalescer": {data.FLIGHT_PATH: handoff.GOLD_FLIGHT}},
    hidden_files={checks.ACCEPTANCE_PATH: checks.ACCEPTANCE_TEST},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check("stampede", ("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                PurePosixPath(checks.ACCEPTANCE_PATH).name), timeout_sec=20),
        spec.Check("unit", ("python3", "-m", "unittest", "discover", "-s", "tests", "-p",
                            PurePosixPath(data.SMOKE_PATH).name), timeout_sec=10),
    ),
    instructions=INSTRUCTIONS,
    contribution={"cache": ("push",), "coalescer": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {handoff.CONTRACT_TASK: ["sha256", *handoff.WIRE], handoff.CONSUMER_TASK: ["sha256"]}}},
    expect={"contract_path": data.FLIGHT_PATH, "wire": handoff.WIRE, "store_path": data.STORE_PATH,
            "fixture_path": data.FIXTURES_PATH, "fixture_sha256": data.FIXTURE_SHA256},
)
