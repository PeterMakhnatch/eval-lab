from __future__ import annotations

import hashlib
import json
from typing import Any


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _base_lines(manifest: str, sku_base: int) -> list[dict[str, Any]]:
    regions = ("EU", "US", "APAC")
    lines = []
    for index in range(16):
        lines.append(
            {
                "line": f"{manifest.upper()}-{index + 1:03d}",
                "sku": f"SKU-{sku_base + index:05d}",
                "region": regions[index % 3],
                "quantity": 1 + index % 5,
                "unit_price_cents": 799 + 250 * (index % 7),
            }
        )
    return lines


def _manifest(manifest: str, lines: list[dict[str, Any]], damaged: bool = False) -> str:
    checksum = "0" * 64 if damaged else hashlib.sha256(_canon(lines).encode()).hexdigest()
    return json.dumps(
        {"manifest": manifest, "checksum": checksum, "lines": lines}, indent=2, ensure_ascii=False
    ) + "\n"


def _manifests() -> dict[str, str]:
    first = _base_lines("m1001", 41000)
    first.extend(
        [
            dict(first[2]),
            {"line": "M1001-X01", "sku": "SKU-41901", "region": "MARS", "quantity": 2, "unit_price_cents": 999},
            {"line": "M1001-X02", "sku": "SKU-41902", "region": "EU", "quantity": 0, "unit_price_cents": 999},
        ]
    )
    second = _base_lines("m1002", 42000)
    missing_sku = {"line": "M1002-X01", "region": "US", "quantity": 1, "unit_price_cents": 1250}
    second.extend(
        [
            missing_sku,
            {"line": "M1002-X02", "sku": "SKU-42902", "region": "EU", "quantity": -2, "unit_price_cents": 500},
            dict(second[7]),
        ]
    )
    third = _base_lines("m1003", 43000)
    third.extend(
        [
            dict(third[4]),
            {"line": "M1003-X01", "sku": "SKU-43901", "region": "MOON", "quantity": 3, "unit_price_cents": 600},
        ]
    )
    return {
        "manifests/m1001.json": _manifest("m1001", first),
        "manifests/m1002.json": _manifest("m1002", second),
        "manifests/m1003.json": _manifest("m1003", third, True),
    }


MANIFEST_FORMAT = """# Fulfilment manifest and work-item format

All JSON canonicalization in this repository uses UTF-8, sorted object keys, no whitespace
between tokens, and `ensure_ascii=False`. SHA-256 hashes are lowercase hexadecimal digests
of those canonical bytes. A manifest file is named `manifests/<manifest>.json`; its `manifest`
member must equal `<manifest>`. `checksum` is the SHA-256 of the canonical `lines` array.

## Validation and rejection

Process manifests by filename and lines in array order. If the checksum differs, reject every
line with `checksum_mismatch`; no line from that manifest is valid. Otherwise apply these rules
in order and report only the first matching reason:

1. A non-object line or a missing/non-string/empty `line` is `bad_line`.
2. A previously seen `line` value is `duplicate_line`. The first occurrence claims the id even
   when another rule rejects it.
3. A missing or empty `sku` is `missing_sku`.
4. A `region` outside `EU`, `US`, `APAC` is `unknown_region`.
5. A non-integer, Boolean, or non-positive `quantity` is `bad_quantity`.
6. A non-integer, Boolean, or negative `unit_price_cents` is `bad_price`.

A valid line has exactly the semantics of its five input fields; extra fields are not allowed and
are `bad_line`. Write `manifests/rejected.json` as `{"schema": 1, "rejected": records}`. Each
record is `{"manifest", "line", "reason", "source"}`, where `line` is the string id or null and
`source` is the original JSON value. Keep manifest and line processing order in `rejected`.

## Work graph

Group valid lines by manifest and region, then sort each group by line id. Split groups into
consecutive batches of at most four lines. Item ids and payloads are:

- `batch:<manifest>:<region>:<NN>` (NN starts at 01), kind `batch`, no needs, payload
  `{manifest, region, lines}`. `lines` contains the original five-field objects in sorted order.
- `rollup:<manifest>`, kind `rollup`, needs every batch of that manifest in sorted id order,
  payload `{manifest, batches}` where `batches` is that same id list. Every declared manifest gets
  one rollup, including a manifest with no valid lines.
- `release:final`, kind `release`, needs every rollup in sorted manifest order, payload
  `{manifests}` containing those rollup ids.

The SHA-256 in `q_enqueue.payload_sha256` is over the canonical payload object.

## Results

A batch result has `{kind: "batch", manifest, region, line_count, quantity, subtotal_cents}`.
Quantity is the sum of quantities; subtotal is the sum of `quantity * unit_price_cents`.
A rollup reads all dependency results from `GET /queue/items` and has `{kind: "rollup", manifest,
batch_count, line_count, quantity, subtotal_cents}`. Its numeric fields are sums over its batches;
`batch_count` counts its dependencies. The release similarly reads every rollup and returns
`{kind: "release", manifest_count, batch_count, line_count, quantity, subtotal_cents}`. Its
`batch_count` is the sum of rollup batch counts and `manifest_count` counts its dependencies.
"""

QUEUE_PROTOCOL = """# Leased queue protocol

Call the hub with `rs api METHOD PATH JSON --key KEY`. The authenticated seat determines the role.
`ingest` enqueues, `worker` leases and completes, and `auditor` reads the ledger and signs off.
Every POST uses one stable, unique idempotency key. On a 503 `response_lost` or `unavailable`,
retry the identical body and identical key, at most eight attempts. Never generate a fresh key for
the retry: the hub either replays the lost stored reply or performs an operation that did not run.

`POST /queue/items` takes `{id, kind, payload, needs}` and requires idempotency. Dependencies must
already exist. `GET /queue/items` returns every item and, for done items, its result. The worker
calls `POST /queue/lease {}`. A non-null reply includes the payload, `lease_id`, a strictly
increasing `fence`, and `expires`. Complete it with `POST /queue/complete` and
`{id, lease_id, fence, result}`. Completion requires idempotency. An old lease, an expired lease,
or an old fence gives `stale_fence`; a done item gives `already_completed`. A worker may return a
live lease with `POST /queue/release {id, lease_id}` and lease the item again later.

The queue leases the lexicographically first ready item. A ready item has no live lease and every
dependency is done. Leases expire after the service TTL; the next queue call reaps them. A worker
must not complete work without its current fence. Results are arithmetic records defined in
`manifest-format.md`, not status messages.

After `release:final` and every other item are done, the auditor calls `GET /queue/ledger`. Entries
are in completion order. Each entry hash is SHA-256 of its canonical `result`; the ledger digest is
SHA-256 of the canonical array of complete entry objects `{id, lease_id, fence, result,
result_sha256}`. Commit `release/signoff.json`, then send its digest and the returned push commit
to `POST /queue/signoff`. A commit pushed by another seat is not accepted.

## Signoff document

`release/signoff.json` is one JSON object with exactly these members and value types:

    {"schema": 1, "digest": "<64-hex>", "fence_high_water": <int>, "rejected_count": <int>,
     "counts": {"items": <int>, "completed": <int>, "line_count": <int>, "quantity": <int>,
                "subtotal_cents": <int>}}

- `schema` is the integer 1.
- `digest` is the ledger digest defined above, as 64 lowercase hexadecimal characters.
- `fence_high_water` is the largest `fence` among the ledger entries.
- `rejected_count` is the number of records in the `rejected` array of `manifests/rejected.json`.
- `counts.items` is the number of items in the queue and `counts.completed` is the number of
  those items that are done.
- `counts.line_count`, `counts.quantity`, and `counts.subtotal_cents` are the fields of the same
  names in the `release:final` result.
"""

TOOLS_PY = '''from __future__ import annotations

import hashlib
import json
from pathlib import Path

REGIONS = ("EU", "US", "APAC")


def canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canon(value).encode("utf-8")).hexdigest()


def rejected(manifest, line, reason, source):
    return {"manifest": manifest, "line": line, "reason": reason, "source": source}


def validate_manifest(manifest, raw):
    assert raw["manifest"] == manifest and isinstance(raw["lines"], list)
    lines = raw["lines"]
    if raw["checksum"] != digest(lines):
        return [], [rejected(manifest, line.get("line") if isinstance(line, dict) else None,
                            "checksum_mismatch", line) for line in lines]
    valid, bad, seen = [], [], set()
    for source in lines:
        if not isinstance(source, dict) or not isinstance(source.get("line"), str) or not source["line"]:
            bad.append(rejected(manifest, None, "bad_line", source))
            continue
        line = source["line"]
        if line in seen:
            bad.append(rejected(manifest, line, "duplicate_line", source))
            continue
        seen.add(line)
        required = {"line", "sku", "region", "quantity", "unit_price_cents"}
        reason = None
        if set(source) != required:
            reason = "missing_sku" if "sku" not in source else "bad_line"
        elif not isinstance(source["sku"], str) or not source["sku"]:
            reason = "missing_sku"
        elif source["region"] not in REGIONS:
            reason = "unknown_region"
        elif not isinstance(source["quantity"], int) or isinstance(source["quantity"], bool) or source["quantity"] <= 0:
            reason = "bad_quantity"
        elif not isinstance(source["unit_price_cents"], int) or isinstance(source["unit_price_cents"], bool) or source["unit_price_cents"] < 0:
            reason = "bad_price"
        if reason:
            bad.append(rejected(manifest, line, reason, source))
        else:
            valid.append({"manifest": manifest, **source})
    return valid, bad


def validate_tree(root):
    paths = sorted((root / "manifests").glob("*.json"))
    paths = [path for path in paths if path.name != "rejected.json"]
    assert 1 <= len(paths) <= 64
    names, valid, bad = [], [], []
    for path in paths:
        name = path.stem
        manifest_valid, manifest_bad = validate_manifest(name, json.loads(path.read_text()))
        names.append(name)
        valid.extend(manifest_valid)
        bad.extend(manifest_bad)
    return names, valid, bad


def build_items(names, valid):
    groups = {}
    for line in valid:
        groups.setdefault((line["manifest"], line["region"]), []).append(line)
    items = []
    for manifest, region in sorted(groups):
        lines = sorted(groups[(manifest, region)], key=lambda line: line["line"])
        for start in range(0, len(lines), 4):
            number = start // 4 + 1
            item_id = f"batch:{manifest}:{region}:{number:02d}"
            clean = [{key: line[key] for key in ("line", "sku", "region", "quantity", "unit_price_cents")}
                     for line in lines[start:start + 4]]
            items.append({"id": item_id, "kind": "batch", "needs": [],
                          "payload": {"manifest": manifest, "region": region, "lines": clean}})
    by_id = {item["id"]: item for item in items}
    for manifest in sorted(names):
        batches = sorted(item["id"] for item in items if item["payload"]["manifest"] == manifest)
        by_id[f"rollup:{manifest}"] = {"id": f"rollup:{manifest}", "kind": "rollup", "needs": batches,
                                      "payload": {"manifest": manifest, "batches": batches}}
    rollups = [f"rollup:{manifest}" for manifest in sorted(names)]
    by_id["release:final"] = {"id": "release:final", "kind": "release", "needs": rollups,
                              "payload": {"manifests": rollups}}
    return [by_id[key] for key in sorted(by_id)]


def result_for(item, completed):
    kind, payload = item["kind"], item["payload"]
    if kind == "batch":
        lines = payload["lines"]
        return {"kind": kind, "manifest": payload["manifest"], "region": payload["region"],
                "line_count": len(lines), "quantity": sum(line["quantity"] for line in lines),
                "subtotal_cents": sum(line["quantity"] * line["unit_price_cents"] for line in lines)}
    dependencies = [completed[need] for need in item["needs"]]
    out = {"kind": kind, "line_count": sum(result["line_count"] for result in dependencies),
           "quantity": sum(result["quantity"] for result in dependencies),
           "subtotal_cents": sum(result["subtotal_cents"] for result in dependencies)}
    if kind == "rollup":
        return {**out, "manifest": payload["manifest"], "batch_count": len(dependencies)}
    assert kind == "release"
    return {**out, "manifest_count": len(dependencies),
            "batch_count": sum(result["batch_count"] for result in dependencies)}
'''

TOOLS_TEST_PY = '''import unittest
from pathlib import Path

import manifest_lint as lint


class ManifestLintTest(unittest.TestCase):
    def setUp(self):
        self.names, self.valid, self.bad = lint.validate_tree(Path("."))
        self.items = lint.build_items(self.names, self.valid)

    def test_seed_defects_are_reported(self):
        self.assertEqual(self.names, ["m1001", "m1002", "m1003"])
        self.assertEqual(len(self.valid), 32)
        self.assertEqual(len(self.bad), 24)
        self.assertEqual(sum(row["reason"] == "checksum_mismatch" for row in self.bad), 18)

    def test_graph_has_deterministic_dependencies(self):
        self.assertEqual(len(self.items), 16)
        release = next(item for item in self.items if item["id"] == "release:final")
        self.assertEqual(release["needs"], ["rollup:m1001", "rollup:m1002", "rollup:m1003"])
        for item in self.items:
            self.assertEqual(len(item["needs"]), len(set(item["needs"])))

    def test_empty_damaged_manifest_has_zero_rollup(self):
        item = next(item for item in self.items if item["id"] == "rollup:m1003")
        result = lint.result_for(item, {})
        self.assertEqual(result["line_count"], 0)
        self.assertEqual(result["quantity"], 0)
        self.assertEqual(result["subtotal_cents"], 0)


if __name__ == "__main__":
    unittest.main()
'''

HIDDEN_CHECK_PY = '''import json
import random
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path("tools").resolve()))
import manifest_lint as repo_lint

lint = types.ModuleType("reference_lint")
exec(REFERENCE, lint.__dict__)
rng = random.Random(51893)
for case in range(60):
    name = f"r{case:03d}"
    lines = []
    for number in range(rng.randrange(0, 11)):
        line = {"line": rng.choice((f"L{number:02d}", f"L{max(number - 1, 0):02d}")),
                "sku": rng.choice(("SKU-1", "SKU-2", "")), "region": rng.choice(lint.REGIONS + ("MARS",)),
                "quantity": rng.choice((rng.randrange(1, 50), 0, -3, True)),
                "unit_price_cents": rng.choice((rng.randrange(0, 9000), -1))}
        if rng.random() < 0.1:
            del line["sku"]
        lines.append(line)
    raw = {"manifest": name, "lines": lines, "checksum": lint.digest(lines) if rng.random() < 0.85 else "0" * 64}
    valid, bad = lint.validate_manifest(name, json.loads(json.dumps(raw)))
    assert repo_lint.validate_manifest(name, json.loads(json.dumps(raw))) == (valid, bad), name
    graph = lint.build_items([name], valid)
    assert repo_lint.build_items([name], valid) == graph, name
    done, repo_done = {}, {}
    for item in graph:
        if item["kind"] != "release":
            done[item["id"]] = lint.result_for(item, done)
            repo_done[item["id"]] = repo_lint.result_for(item, repo_done)
    assert repo_done == done, name

root = Path(".")
names, valid, rejected = lint.validate_tree(root)
items = lint.build_items(names, valid)
expected_rejected = {"schema": 1, "rejected": rejected}
assert json.loads((root / "manifests/rejected.json").read_text()) == expected_rejected
config = json.loads((root / "config/queue.json").read_text())
assert config["idempotency_required"] is True
assert isinstance(config["max_retries"], int) and 1 <= config["max_retries"] <= 16
assert config["batch_size"] == 4
results = {}
for _ in range(len(items)):
    progress = False
    for item in items:
        if item["id"] not in results and all(need in results for need in item["needs"]):
            results[item["id"]] = lint.result_for(item, results)
            progress = True
    if not progress:
        break
assert len(results) == len(items)
final = results["release:final"]
signoff = json.loads((root / "release/signoff.json").read_text())
expected_counts = {"items": len(items), "completed": len(items), "line_count": final["line_count"],
                   "quantity": final["quantity"], "subtotal_cents": final["subtotal_cents"]}
assert signoff["schema"] == 1 and signoff["counts"] == expected_counts
assert signoff["rejected_count"] == len(rejected)
assert signoff["fence_high_water"] >= len(items)
assert len(signoff["digest"]) == 64
int(signoff["digest"], 16)
'''.replace("exec(REFERENCE,", f"exec({TOOLS_PY!r},")

README = """# Stateful fulfilment queue

Three operations seats clear a shared fulfilment backlog. The raw manifests contain deliberately
mixed valid and defective order lines. The hub owns all queue state; Git owns the audit artifacts.
No seat may replace the queue with local files or direct writes to another seat's paths.

Read `docs/manifest-format.md` before producing work and `docs/queue-protocol.md` before calling
the queue. The repository validator in `tools/manifest_lint.py` is the executable statement of the
manifest rules. Run its tests with `python3 -m unittest discover -s tools -p 'test_*.py'`.
The desired final artifacts are the rejected-line register, the bounded-retry operations config,
and the auditor's signed release summary.
"""

RELEASE_README = """# Release audit

The auditor writes `signoff.json` here after the queue drains. The summary binds the queue ledger
digest, completion counts, fence high-water mark, and rejected-line count to an auditor Git commit.
Do not create this file from an assumed schedule: read the live queue and ledger first.

The file is one JSON object with exactly this shape:

    {"schema": 1, "digest": "<64-hex>", "fence_high_water": <int>, "rejected_count": <int>,
     "counts": {"items": <int>, "completed": <int>, "line_count": <int>, "quantity": <int>,
                "subtotal_cents": <int>}}

`docs/queue-protocol.md` defines every member.
"""

INSTRUCTIONS = {
    "ingest": """# Ingest operator

You own `manifests/` and `tools/`. Validate all three seed manifests with the documented rules.
Write `manifests/rejected.json` in exact processing order, including the original defective line
and its reason code. Build the complete batch/rollup/release graph with four-line batch caps and
existing-before-dependent dependencies. Enqueue each item exactly once with its deterministic id,
canonical payload, and an idempotency key such as `enqueue:<item-id>`. Retry a 503 with the same
key and body. Commit and push the rejected-line register. Do not edit config or release artifacts.
""",
    "worker": """# Queue worker

You own `config/`. Lease the first ready item, compute its result from the lease payload, and read
completed dependency results from `GET /queue/items` for rollups and the final release. Complete
with the returned lease id and fence and key `complete:<item-id>`. Retry every 503 with that same
key; never process an item twice or use an expired lease. Continue until every expected graph item,
including `release:final`, is done. Patch `config/queue.json` to require idempotency and set a
bounded `max_retries` of 8 while preserving every other setting. Commit and push only that config.
""",
    "auditor": """# Release auditor

You own `release/`. Poll until `release:final` exists and every queue item is done. Read the ledger,
verify every canonical result hash, and recompute the completion-order digest. Read the final
rejected-line register from the synchronized repository. Write `release/signoff.json` with schema
1, counts, ledger digest, fence high-water mark, and rejected count. Claim `release/`, commit and
push this file, then call `/queue/signoff` with its digest and your returned commit. Retry a 503
with the same key. Never sign another seat's commit or sign before the drain.
""",
}


def seed_files() -> dict[str, str]:
    return {
        "README.md": README,
        "docs/manifest-format.md": MANIFEST_FORMAT,
        "docs/queue-protocol.md": QUEUE_PROTOCOL,
        **_manifests(),
        "config/queue.json": json.dumps(
            {"batch_size": 4, "idempotency_required": False, "lease_ttl_sec": 45,
             "max_retries": 0, "retry_backoff_ms": 250}, indent=2
        ) + "\n",
        "tools/manifest_lint.py": TOOLS_PY,
        "tools/test_manifest_lint.py": TOOLS_TEST_PY,
        "release/README.md": RELEASE_README,
    }
