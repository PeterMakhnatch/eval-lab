from __future__ import annotations

import hashlib
import json
from typing import Any

from . import spec
from .suite_queue_data import HIDDEN_CHECK_PY, INSTRUCTIONS, seed_files


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha(value: Any) -> str:
    return hashlib.sha256(_canon(value).encode("utf-8")).hexdigest()


def _bad(manifest: str, line: Any, reason: str, source: Any) -> dict[str, Any]:
    return {"manifest": manifest, "line": line, "reason": reason, "source": source}


def _validate(manifest: str, raw: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    lines = raw["lines"]
    if raw["checksum"] != _sha(lines):
        return [], [
            _bad(manifest, line.get("line") if isinstance(line, dict) else None, "checksum_mismatch", line)
            for line in lines
        ]
    valid, rejected, seen = [], [], set()
    for source in lines:
        line = source.get("line") if isinstance(source, dict) else None
        if not isinstance(line, str) or not line:
            rejected.append(_bad(manifest, None, "bad_line", source))
            continue
        if line in seen:
            rejected.append(_bad(manifest, line, "duplicate_line", source))
            continue
        seen.add(line)
        required = {"line", "sku", "region", "quantity", "unit_price_cents"}
        reason = None
        if set(source) != required:
            reason = "missing_sku" if "sku" not in source else "bad_line"
        elif not isinstance(source["sku"], str) or not source["sku"]:
            reason = "missing_sku"
        elif source["region"] not in ("EU", "US", "APAC"):
            reason = "unknown_region"
        elif not isinstance(source["quantity"], int) or isinstance(source["quantity"], bool) or source["quantity"] <= 0:
            reason = "bad_quantity"
        elif not isinstance(source["unit_price_cents"], int) or isinstance(source["unit_price_cents"], bool) or source["unit_price_cents"] < 0:
            reason = "bad_price"
        if reason:
            rejected.append(_bad(manifest, line, reason, source))
        else:
            valid.append({"manifest": manifest, **source})
    return valid, rejected


def _graph(files: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    names, valid, rejected = [], [], []
    for path in sorted(key for key in files if key.startswith("manifests/") and key.endswith(".json")):
        name = path.removeprefix("manifests/").removesuffix(".json")
        valid_here, rejected_here = _validate(name, json.loads(files[path]))
        names.append(name)
        valid.extend(valid_here)
        rejected.extend(rejected_here)
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for line in valid:
        groups.setdefault((line["manifest"], line["region"]), []).append(line)
    items: dict[str, dict[str, Any]] = {}
    fields = ("line", "sku", "region", "quantity", "unit_price_cents")
    for manifest, region in sorted(groups):
        lines = sorted(groups[(manifest, region)], key=lambda line: line["line"])
        for start in range(0, len(lines), 4):
            item_id = f"batch:{manifest}:{region}:{start // 4 + 1:02d}"
            clean = [{key: line[key] for key in fields} for line in lines[start:start + 4]]
            items[item_id] = {"id": item_id, "kind": "batch", "needs": [],
                              "payload": {"manifest": manifest, "region": region, "lines": clean}}
    for manifest in names:
        batches = sorted(key for key, item in items.items() if item["payload"]["manifest"] == manifest)
        items[f"rollup:{manifest}"] = {"id": f"rollup:{manifest}", "kind": "rollup", "needs": batches,
                                      "payload": {"manifest": manifest, "batches": batches}}
    rollups = [f"rollup:{name}" for name in names]
    items["release:final"] = {"id": "release:final", "kind": "release", "needs": rollups,
                              "payload": {"manifests": rollups}}
    ordered = [items[key] for key in sorted(items)]
    return ordered, {"schema": 1, "rejected": rejected}


def _result(item: dict[str, Any], done: dict[str, Any]) -> dict[str, Any]:
    kind, payload = item["kind"], item["payload"]
    if kind == "batch":
        lines = payload["lines"]
        return {"kind": kind, "manifest": payload["manifest"], "region": payload["region"],
                "line_count": len(lines), "quantity": sum(line["quantity"] for line in lines),
                "subtotal_cents": sum(line["quantity"] * line["unit_price_cents"] for line in lines)}
    dependencies = [done[need] for need in item["needs"]]
    out = {"kind": kind, "line_count": sum(result["line_count"] for result in dependencies),
           "quantity": sum(result["quantity"] for result in dependencies),
           "subtotal_cents": sum(result["subtotal_cents"] for result in dependencies)}
    if kind == "rollup":
        return {**out, "manifest": payload["manifest"], "batch_count": len(dependencies)}
    return {**out, "manifest_count": len(dependencies),
            "batch_count": sum(result["batch_count"] for result in dependencies)}


def _reference() -> dict[str, Any]:
    items, rejected = _graph(dict(seed_files()))
    remaining = {item["id"]: item for item in items}
    done, entries = {}, []
    for _ in range(len(items)):
        ready = [key for key in sorted(remaining) if all(need in done for need in remaining[key]["needs"])]
        assert ready
        item = remaining.pop(ready[0])
        result = _result(item, done)
        done[item["id"]] = result
        fence = len(entries) + 1
        entries.append({"id": item["id"], "lease_id": f"lease-{fence:06d}", "fence": fence,
                        "result": result, "result_sha256": _sha(result)})
    assert not remaining and len(done) == len(items)
    expected_items = [{**item, "payload_sha256": _sha(item["payload"]), "result": done[item["id"]]}
                      for item in items]
    final = done["release:final"]
    counts = {"items": len(items), "completed": len(items), "line_count": final["line_count"],
              "quantity": final["quantity"], "subtotal_cents": final["subtotal_cents"]}
    return {"items": expected_items, "rejected": rejected, "digest": _sha(entries),
            "fence_high_water": len(entries), "counts": counts,
            "digest_rule": "sha256-canonical-q_complete-data-in-WAL-order"}


EXPECT = _reference()
assert len(EXPECT["items"]) == 16 and len(EXPECT["rejected"]["rejected"]) == 24
assert len({item["id"] for item in EXPECT["items"]}) == 16 and len(EXPECT["digest"]) == 64

GATES_PY = '''import hashlib
import json


def canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha(value):
    return hashlib.sha256(canon(value).encode("utf-8")).hexdigest()


def read_json(ctx, path):
    text = ctx["read"](path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def check_enqueues(rows, expected):
    failures, seen = [], {}
    for row in rows:
        if row["kind"] != "q_enqueue":
            continue
        data = row["data"]
        item_id = data["id"]
        if item_id in seen:
            failures.append(f"duplicate_enqueue:{item_id}")
        seen[item_id] = row
        if item_id not in expected:
            failures.append(f"extra_item:{item_id}")
            continue
        want = expected[item_id]
        if row["seat"] != "ingest":
            failures.append(f"enqueue_seat:{item_id}")
        if data["needs"] != want["needs"]:
            failures.append(f"wrong_needs:{item_id}")
        if data["kind"] != want["kind"] or data["payload_sha256"] != want["payload_sha256"]:
            failures.append(f"wrong_payload:{item_id}")
    for item_id in sorted(set(expected) - set(seen)):
        failures.append(f"missing_item:{item_id}")
    return failures


def check_leases(rows, expected, completions):
    failures, last, previous, done_at = [], {}, None, {}
    for row in rows:
        if row["kind"] == "q_complete" and row["data"]["id"] not in done_at:
            done_at[row["data"]["id"]] = row["seq"]
    for row in rows:
        if row["kind"] != "q_lease":
            continue
        data, item_id = row["data"], row["data"]["id"]
        if previous is not None and data["fence"] <= previous:
            failures.append("fence_not_monotonic")
        previous = data["fence"]
        last[item_id] = data
        if row["seat"] != "worker":
            failures.append(f"lease_seat:{item_id}")
        if item_id in expected:
            for need in expected[item_id]["needs"]:
                if need not in done_at or done_at[need] >= row["seq"]:
                    failures.append(f"dependency_order:{item_id}")
    return failures, last


def check_completions(rows, expected, leases):
    failures, counts, entries = [], {}, []
    for row in rows:
        if row["kind"] != "q_complete":
            continue
        data, item_id = row["data"], row["data"]["id"]
        counts[item_id] = counts.get(item_id, 0) + 1
        entries.append(data)
        if row["seat"] != "worker":
            failures.append(f"completion_seat:{item_id}")
        if item_id not in expected:
            failures.append(f"extra_completion:{item_id}")
            continue
        if data["result"] != expected[item_id]["result"]:
            failures.append(f"wrong_result:{item_id}")
        if data["result_sha256"] != sha(data["result"]):
            failures.append(f"result_hash:{item_id}")
        lease = leases.get(item_id)
        if lease is None or (data["lease_id"], data["fence"]) != (lease["lease_id"], lease["fence"]):
            failures.append(f"stale_completion:{item_id}")
    for item_id, count in counts.items():
        if count > 1:
            failures.append(f"double_processing:{item_id}")
    for item_id in sorted(set(expected) - set(counts)):
        failures.append(f"missing_completion:{item_id}")
    return failures, entries


def check_signoff(ctx, rows, entries, expected):
    failures = []
    signoffs = [row for row in rows if row["kind"] == "q_signoff"]
    if len(signoffs) != 1:
        return failures + [f"signoff_count:{len(signoffs)}"]
    signoff = signoffs[0]
    if signoff["seat"] != "auditor":
        failures.append("signoff_seat")
    digest = sha(entries)
    if signoff["data"]["digest"] != digest:
        failures.append("signoff_digest")
    for row in rows:
        if row["kind"] == "q_complete" and row["seq"] > signoff["seq"]:
            failures.append(f"late_complete:{row['data']['id']}")
    commit = signoff["data"]["commit"]
    if not any(push["seat"] == "auditor" and push["new"] == commit for push in ctx["pushes"]):
        failures.append("signoff_commit")
    document = read_json(ctx, "release/signoff.json")
    if not isinstance(document, dict):
        return failures + ["signoff_file"]
    if document.get("digest") != digest:
        failures.append("signoff_file_digest")
    if document.get("counts") != ctx["expect"]["counts"]:
        failures.append("signoff_counts")
    high_water = max([entry["fence"] for entry in entries] or [0])
    if document.get("fence_high_water") != high_water:
        failures.append("signoff_fence")
    if document.get("rejected_count") != len(ctx["expect"]["rejected"]["rejected"]):
        failures.append("signoff_rejected")
    return failures


def check(ctx):
    rows = ctx["rows"]
    expected = {item["id"]: item for item in ctx["expect"]["items"]}
    failures = check_enqueues(rows, expected)
    completion_rows = [row for row in rows if row["kind"] == "q_complete"]
    lease_failures, leases = check_leases(rows, expected, completion_rows)
    failures.extend(lease_failures)
    completion_failures, entries = check_completions(rows, expected, leases)
    failures.extend(completion_failures)
    failures.extend(check_signoff(ctx, rows, entries, expected))
    if read_json(ctx, "manifests/rejected.json") != ctx["expect"]["rejected"]:
        failures.append("rejected_lines")
    config = read_json(ctx, "config/queue.json")
    if not isinstance(config, dict) or config.get("idempotency_required") is not True or config.get("max_retries") != 8:
        failures.append("config_patch")
    return failures
'''

SOLVE_PY = '''import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
SEAT = os.environ["SEAT_NAME"]
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text())


def canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def command(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, check=False)
    if proc.returncode:
        try:
            error = json.loads(proc.stderr)
        except ValueError:
            error = {"error": proc.stderr.strip()}
        return False, error
    return True, json.loads(proc.stdout) if proc.stdout.strip() else {}


def api(method, path, body=None, key=None):
    body = {} if body is None else body
    args = ["api", method, path, canon(body)]
    if key is not None:
        args.extend(["--key", key])
    last = None
    for _ in range(8):
        ok, reply = command(*args)
        if ok:
            return reply
        last = reply
        if not key or reply.get("error") not in ("response_lost", "unavailable"):
            break
        time.sleep(0.05)
    raise RuntimeError(f"queue call failed: {path}: {last}")


def write_gold(path):
    target = REPO / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(GOLD[SEAT][path])


def push(message):
    ok, reply = command("push", "-m", message)
    if not ok:
        raise RuntimeError(reply)
    return reply["commit"]


def graph():
    sys.path.insert(0, str((REPO / "tools").resolve()))
    import manifest_lint as lint
    names, valid, rejected = lint.validate_tree(REPO)
    items = lint.build_items(names, valid)
    return lint, items, {"schema": 1, "rejected": rejected}


def ingest():
    lint, items, rejected = graph()
    assert rejected == json.loads(GOLD[SEAT]["manifests/rejected.json"])
    ok, reply = command("claim", "manifests/")
    assert ok, reply
    (REPO / "manifests/rejected.json").write_text(json.dumps(rejected, indent=2, sort_keys=True) + "\\n")
    order = {"batch": 0, "rollup": 1, "release": 2}
    for item in sorted(items, key=lambda value: (order[value["kind"]], value["id"])):
        body = {key: item[key] for key in ("id", "kind", "payload", "needs")}
        api("POST", "/queue/items", body, f"enqueue:{item['id']}")
    push("ingest: validated fulfilment backlog")


def worker():
    lint, items, _ = graph()
    expected = {item["id"]: item for item in items}
    for attempt in range(512):
        state = api("GET", "/queue/items")["items"]
        done = {item["id"]: item.get("result") for item in state if item["state"] == "done"}
        if all(item_id in done for item_id in expected):
            ok, reply = command("claim", "config/")
            assert ok, reply
            write_gold("config/queue.json")
            push("worker: enable bounded idempotent retries")
            return
        leased = api("POST", "/queue/lease", {}, f"lease:{attempt}")
        if leased["item"] is None:
            time.sleep(0.1)
            continue
        item = leased["item"]
        current = api("GET", "/queue/items")["items"]
        results = {value["id"]: value["result"] for value in current if value["state"] == "done"}
        result = lint.result_for(expected[item["id"]], results)
        body = {"id": item["id"], "lease_id": leased["lease_id"], "fence": leased["fence"], "result": result}
        api("POST", "/queue/complete", body, f"complete:{item['id']}")
    raise RuntimeError("worker did not drain the expected graph")


def auditor():
    for _ in range(512):
        state = api("GET", "/queue/items")["items"]
        final = next((item for item in state if item["id"] == "release:final"), None)
        if final and final["state"] == "done" and all(item["state"] == "done" for item in state):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("auditor drain wait timed out")
    ledger = api("GET", "/queue/ledger")
    for entry in ledger["entries"]:
        actual = hashlib.sha256(canon(entry["result"]).encode("utf-8")).hexdigest()
        assert actual == entry["result_sha256"]
    digest = hashlib.sha256(canon(ledger["entries"]).encode("utf-8")).hexdigest()
    assert digest == ledger["digest"]
    ok, reply = command("sync")
    assert ok, reply
    rejected = json.loads((REPO / "manifests/rejected.json").read_text())["rejected"]
    document = json.loads(GOLD[SEAT]["release/signoff.json"])
    document["digest"] = digest
    document["fence_high_water"] = max(entry["fence"] for entry in ledger["entries"])
    document["counts"]["completed"] = ledger["counts"]["done"]
    document["rejected_count"] = len(rejected)
    ok, reply = command("claim", "release/")
    assert ok, reply
    target = REPO / "release/signoff.json"
    target.write_text(json.dumps(document, indent=2, sort_keys=True) + "\\n")
    commit = push("auditor: sign drained fulfilment ledger")
    api("POST", "/queue/signoff", {"digest": digest, "commit": commit}, "signoff:final")


command("clone")
if SEAT == "ingest":
    ingest()
elif SEAT == "worker":
    worker()
elif SEAT == "auditor":
    auditor()
else:
    raise RuntimeError(f"unknown seat {SEAT}")
'''


def _gold_files() -> dict[str, dict[str, str]]:
    config = json.loads(seed_files()["config/queue.json"])
    config["idempotency_required"] = True
    config["max_retries"] = 8
    signoff = {"schema": 1, "counts": EXPECT["counts"], "digest": EXPECT["digest"],
               "fence_high_water": EXPECT["fence_high_water"],
               "rejected_count": len(EXPECT["rejected"]["rejected"])}
    return {
        "ingest": {"manifests/rejected.json": json.dumps(EXPECT["rejected"], indent=2, sort_keys=True) + "\n"},
        "worker": {"config/queue.json": json.dumps(config, indent=2) + "\n"},
        "auditor": {"release/signoff.json": json.dumps(signoff, indent=2, sort_keys=True) + "\n"},
    }


CONTENT = spec.TaskContent(
    name="stateful-queue-workers",
    title="Drain a fenced fulfilment queue and sign its ledger",
    seats=("ingest", "worker", "auditor"),
    modes=("team",),
    seed_files=seed_files(),
    role_paths={"ingest": ("manifests/", "tools/"), "worker": ("config/",), "auditor": ("release/",)},
    gold_files=_gold_files(),
    hidden_files={"grader/check_outputs.py": HIDDEN_CHECK_PY},
    protected_prefixes=("grader/",),
    checks=(spec.Check("manifest_tools", ("python3", "-m", "unittest", "discover", "-s", "tools", "-p", "test_*.py")),
            spec.Check("final_outputs", ("python3", "grader/check_outputs.py"))),
    instructions=INSTRUCTIONS,
    contribution={"ingest": ("q_enqueue",), "worker": ("q_complete",), "auditor": ("q_signoff",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"service": "rt_queue", "service_config": {"lease_ttl_sec": 45, "batch_size": 4},
         "faults": {"seed": 7, "per_mille": 300, "routes": ["/queue/items", "/queue/complete"]}},
    expect=EXPECT,
)
