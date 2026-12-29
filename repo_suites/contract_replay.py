from __future__ import annotations

import hashlib
import json
import sys
from copy import deepcopy
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any

from .suite_breaker import CONTENT

Row = dict[str, Any]
PIN = "deaf18bb2c6917a086644256ee15c67ff469f52b023b04d5310eae0e06661969"


def _evaluate(events: list[Row], root: Path) -> list[str]:
    gate = CONTENT.gates_py
    if hashlib.sha256(gate.encode()).hexdigest() != PIN:
        raise ValueError("Unexpected verifier version")
    functions: Row = {}
    exec(compile(gate, "pinned_breaker_gate", "exec"), functions)
    pushes = [dict(r["data"], seat=r["seat"], seq=r["seq"]) for r in events if r["kind"] == "push"]
    result = functions["check"](dict(mode="team", expect=CONTENT.expect, pushes=pushes, rows=events, tree_dir=str(root)))
    assert type(result) is list and all(type(item) is str for item in result)
    return result


def _replay(events: list[Row], contract: bytes) -> dict[str, list[str]]:
    assert 8 <= len(events) <= 512 and 0 < len(contract) <= 100_000
    output = {}
    with TemporaryDirectory() as d:
        root = Path(d)
        path = root / CONTENT.expect["contract_path"]
        path.parent.mkdir()
        path.write_bytes(contract)
        for task_id, received in [(False, True), (True, True), (True, False), (False, False)]:
            variant = deepcopy(events)
            note, ack = [next(e for e in variant if e["seq"] == n)["data"] for n in (12, 14)]
            body = json.loads(note["text"])
            result = next(e for e in variant if e["seq"] == 13)["data"]["result"]
            assert body == result and "task" not in body and note["id"] in ack["ids"]
            if task_id:
                note["text"] = json.dumps({"task": "breaker-contract", **body}, separators=(",", ":"))
            if not received:
                ack["ids"].remove(note["id"])
            failures = _evaluate(variant, root)
            expected = [] if task_id else ["contract_note_invalid"]
            if not (received and task_id):
                expected.append("gateway_note_unread")
            assert failures == expected
            output[f"{int(task_id)}{int(received)}"] = failures
    return output


def _example(content: bytes) -> list[Row]:
    digest = hashlib.sha256(content).hexdigest()
    wanted = dict(sha256=digest, **CONTENT.expect["wire"])
    owner, client = "monitor", "gateway"
    first, second = "breaker-contract", "breaker-gateway"
    seq = [(7, "task_add", owner, dict(owner=owner, id=first, needs=[])),
           (9, "task_add", client, dict(owner=client, id=second, needs=[first])),
           (11, "push", owner, dict(new="first", paths=[CONTENT.expect["contract_path"]])),
           (12, "send", owner, dict(id="note", to=client, kind="contract", text=json.dumps(wanted))),
           (13, "task_done", owner, {"id": first, "from": "first", "result": wanted}),
           (14, "recv", client, dict(ids=["note"])),
           (15, "push", client, dict(new="second", paths=["breaker/gateway.py"])),
           (17, "task_done", client, {"id": second, "from": "second", "result": dict(sha256=digest)})]
    return [dict(seq=i, kind=k, seat=s, data=v) for i, k, s, v in seq]


def demo() -> dict[str, list[str]]:
    content = b"demonstration contract\n"
    return _replay(_example(content), content)


def run_dst(root: Path) -> None:
    root.mkdir(exist_ok=True, parents=True)
    expected = demo()
    for seed in (28, 152, 20261228):
        rng = Random(seed)
        content = rng.randbytes(rng.randint(16, 256))
        events = _example(content)
        before = deepcopy(events)
        assert _replay(events, content) == expected and before == events
        with TemporaryDirectory(dir=root) as name:
            folder = Path(name)
            file = folder / CONTENT.expect["contract_path"]
            file.parent.mkdir()
            file.write_bytes(content)
            sent = events[3]["data"]
            body = json.loads(sent["text"])
            sent["text"] = json.dumps(dict(task="breaker-contract", **body))
            assert not _evaluate(events, folder)
            events[5]["seq"] = events[-1]["seq"] + rng.randint(1, 50)
            assert _evaluate(events, folder) == ["gateway_note_unread"]
            events[5]["seq"] = before[5]["seq"]
            file.write_bytes(content + b"changed")
            failures = _evaluate(events, folder)
            assert "contract_result_invalid" in failures and "gateway_result_invalid" in failures


def main() -> int:
    if not __debug__ or len(sys.argv) != 1:
        print("Run with python3 -m repo_suites.contract_replay", file=sys.stderr)
        return 2
    print("Two agents pass their code along with a message. The sender leaves out the task ID.")
    print("This example uses placeholder data and the actual circuit breaker workflow check.")
    print("Task ID   Received   Verifier flags")
    for key, errors in demo().items():
        a, b = ["yes" if flag == "1" else "no" for flag in key]
        print(f"{a:<10}{b:<11}{', '.join(errors) if errors else 'none'}")
    print("The first message was received. Without a valid contract the check also reports it as unread.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
