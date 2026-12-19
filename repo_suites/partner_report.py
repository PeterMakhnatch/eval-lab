from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

from . import partner_check as partners
from .rt_common import canon, sha256_text

Row = dict[str, Any]
Edge = tuple[str, str]
MAX_FILES = 2048
MAX_EXAMPLES = 8
MAX_REFERENCES = 8
MAX_BYTES = 128 * 1024
FILES = {"events.jsonl", "repo.bundle", "reward.json", "task.json"}
LIMIT = ("Saved receipts describe mixed trees and their synthetic histories. "
         "A gate can reject a stale history even when the implementation works. "
         "This report checks consistency, not authorship. Pairs can reuse runs.")


def need(ok: object) -> None:
    if not ok:
        raise ValueError("inconsistent partner evidence")


def unique(parts: list[tuple[str, Any]]) -> Row:
    result = dict(parts)
    need(len(result) == len(parts))
    return result


def invalid(_: str) -> None:
    raise ValueError("invalid number")


def read(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_BYTES)
        data = stream.read(MAX_BYTES + 1)
        need(len(data) == info.st_size and os.fstat(fd).st_mtime_ns == info.st_mtime_ns)
        return data


def digest(value: str) -> bool:
    return re.fullmatch("[a-f0-9]{64}", value) is not None


def label(value: str) -> bool:
    return re.fullmatch("[a-zA-Z0-9_.-]{1,100}", value) is not None


def inspect_cell(cell: Row, control: bool, task: str) -> Row:
    checks, gates = cell["checks"], cell["gates"]
    need(isinstance(checks, dict) and 0 < len(checks) < 32)
    need(all(label(k) and type(v) is bool for k, v in checks.items()))
    need(cell["passed"] is all(checks.values()))
    need(isinstance(gates, list) and len(gates) < 24 and len(set(gates)) == len(gates))
    need(all(label(k) for k in gates))
    need(not control or (cell["passed"] and not gates))
    files = cell["files_sha256"]
    need(isinstance(files, dict) and files.keys() == FILES and files["task.json"] == task)
    need(all(digest(v) for v in files.values()))
    need(all(digest(cell[k]) for k in ("event_head", "tree_sha256", "source_sha256", "summary_sha256")))
    runtime = cell["runtime"]
    need(isinstance(runtime, list) and len(runtime) == 2)
    need(all(isinstance(v, str) and 0 < len(v) < 128 and v.isprintable() for v in runtime))
    return dict(passed=cell["passed"], gates=sorted(gates), checks=checks, tree=cell["tree_sha256"])


def validate(row: Row) -> tuple[str, list[str], list[Row]]:
    need(row["status"] == "compared" and row["stage"] == "complete")
    need(all(label(row[k]) for k in ("task", "mode", "orchestration_mode")))
    need(all(digest(row[k]) for k in ("task_sha256", "config_sha256", "current_verifier_sha256")))
    need(re.fullmatch("[0-9a-f]{40}", row["base"]) and re.fullmatch("sha256:[0-9a-f]{64}", row["image"]))
    seats = row["seats"]
    need(isinstance(seats, list) and len(seats) == len(set(seats)) == 2 and all(label(k) for k in seats))
    cells = row["cells"]
    need(isinstance(cells, dict) and cells.keys() == {"AA", "BB", "AB", "BA"})
    first = cells["AA"]
    normalized = []
    for key in ("AA", "BB", "AB", "BA"):
        cell = cells[key]
        normalized.append(inspect_cell(cell, key in ("AA", "BB"), row["task_sha256"]))
        need(first["runtime"] == cell["runtime"] and first["source_sha256"] == cell["source_sha256"])
        need(first["checks"].keys() == cell["checks"].keys())
        if key in ("AB", "BA"):
            kept = cells[key[0] * 2]
            need(cell["summary_sha256"] == kept["summary_sha256"])
            need(cell["files_sha256"]["reward.json"] == kept["files_sha256"]["reward.json"])
    need(len({v["tree"] for v in normalized}) == 4)
    count = sum(c["passed"] for c in normalized[2:])
    need(type(row["cross_passes"]) is int and row["cross_passes"] == count)
    need(row["reason"] == ("neither", "one", "both")[count])
    keys = [sha256_text(canon(cells[k]["files_sha256"])) for k in ("AA", "BB")]
    need(keys[0] != keys[1])
    group = [row[k] for k in (*partners.MATCH, "seats", "image")]
    group.extend([first["source_sha256"], first["runtime"]])
    return sha256_text(canon(group)), keys, normalized[2:]


class Group:
    def __init__(self, key: str, row: Row) -> None:
        self.info = dict(cohort=key, task=row["task"], workflow=row["orchestration_mode"],
                         source=row["cells"]["AA"]["source_sha256"])
        self.seats = tuple(row["seats"])
        self.originals: dict[str, str] = {}
        self.edges: dict[Edge, list[Row]] = {}
        self.inputs: dict[Edge, tuple[int, str]] = {}
        self.checks = sorted(row["cells"]["AA"]["checks"])

    def add(self, row: Row, keys: list[str], swaps: list[Row], number: int) -> None:
        need(sorted(row["cells"]["AA"]["checks"]) == self.checks)
        for key, arm in zip(keys, ("AA", "BB"), strict=True):
            record = sha256_text(canon(row["cells"][arm]))
            need(self.originals.setdefault(key, record) == record)
        a, b = keys
        if a > b:
            a, b = b, a
            swaps = list(reversed(swaps))
        need(self.edges.setdefault((a, b), swaps) == swaps)
        self.inputs.setdefault((a, b), (number, keys[0]))

    def _swap(self, first: str, second: str) -> Row:
        edge = min(first, second), max(first, second)
        number, original_a = self.inputs[edge]
        cell = self.edges[edge][int(first != edge[0])]
        failed = sorted(k for k, passed in cell["checks"].items() if not passed)
        assert cell["passed"] == (not failed) and original_a in edge
        return dict(file=number, cell="AB" if first == original_a else "BA",
                    roles=dict(zip(self.seats, (first, second), strict=True)),
                    failed_checks=failed, gates=cell["gates"])

    def _example(self, a: str, b: str, common: set[str], fixed: str | None) -> Row:
        failed = [v for v in (self._swap(a, b), self._swap(b, a)) if v["failed_checks"]]
        references: list[Row] = []
        for c in sorted(common)[:MAX_REFERENCES]:
            passing = []
            for partner in (a, b):
                if fixed is None or fixed == self.seats[0]:
                    passing.append(self._swap(c, partner))
                if fixed is None or fixed == self.seats[1]:
                    passing.append(self._swap(partner, c))
            assert len(passing) == (4 if fixed is None else 2) and all(not v["failed_checks"] for v in passing)
            references.append(dict(reference=c, passing_swaps=passing))
        assert failed and references
        sample = references[0]
        return dict(left=a, right=b, reference=sample["reference"], choices=len(common),
                    failed_file=failed[0]["file"], left_file=sample["passing_swaps"][0]["file"],
                    right_file=sample["passing_swaps"][-1]["file"], failed_swaps=failed, references=references)

    def _witnesses(self, failed: list[Edge], graph: dict[str, set[str]], fixed: str | None) -> Row:
        examples = []
        hits = 0
        for a, b in failed:
            common = graph[a] & graph[b]
            if common:
                hits += 1
                if len(examples) < MAX_EXAMPLES:
                    examples.append(self._example(a, b, common, fixed))
        return dict(shared_reference=hits, examples=examples)

    def references(self) -> Row:
        first: dict[str, set[str]] = {k: set() for k in self.originals}
        second: dict[str, set[str]] = {k: set() for k in self.originals}
        failed = []
        for (a, b), (ab, ba) in sorted(self.edges.items()):
            if ab["passed"]:
                first[b].add(a)
                second[a].add(b)
            if ba["passed"]:
                first[a].add(b)
                second[b].add(a)
            if not (ab["passed"] and ba["passed"]):
                failed.append((a, b))
        mutual = {k: first[k] & second[k] for k in self.originals}
        fixed = {name: self._witnesses(failed, graph, name)
                 for name, graph in zip(self.seats, (first, second), strict=True)}
        return dict(failing_pairs=len(failed), fixed_role=fixed, **self._witnesses(failed, mutual, None))

    def describe(self) -> Row:
        rows = [c for edge in self.edges.values() for c in edge]
        codes = sum(c["passed"] for c in rows)
        clear = sum(not c["gates"] for c in rows)
        both = sum(c["passed"] and not c["gates"] for c in rows)
        signals = len({tuple(c["gates"]) for c in rows})
        assert 0 <= both <= min(codes, clear) <= len(rows) == 2 * len(self.edges)
        return dict(**self.info, seats=list(self.seats), pairs=len(self.edges), originals=len(self.originals), swaps=len(rows),
                    code_pass=codes, workflow_clear=clear, both=both, gate_patterns=signals,
                    code_varies=0 < codes < len(rows), reference_check=self.references())


def summary(paths: list[Path]) -> Row:
    need(0 < len(paths) <= MAX_FILES)
    groups: dict[str, Group] = {}
    index: dict[str, Row] = {}
    unseen, total = 0, 0
    for i, path in enumerate(paths, 1):
        raw = read(path)
        total += len(raw)
        need(total <= 32 * 1024 * 1024)
        row = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
        need(isinstance(row, dict) and row["schema"] == partners.SCHEMA)
        if row["status"] == "unmeasured":
            unseen += 1
            continue
        key, ids, swaps = validate(row)
        if key not in groups:
            groups[key] = Group(key, row)
        groups[key].add(row, ids, swaps, i)
        for run, cell in zip(ids, ("AA", "BB"), strict=True):
            index.setdefault(run, dict(file=i, cell=cell))
    items = [groups[k].describe() for k in sorted(groups)]
    pairs = sum(r["pairs"] for r in items)
    totals = {k: sum(r[k] for r in items) for k in ("swaps", "code_pass", "workflow_clear", "both")}
    assert totals["swaps"] == pairs * 2 and pairs + unseen <= len(paths)
    return dict(schema="repo_suites.partner-report.v1", files=len(paths), pairs=pairs,
                unmeasured=unseen, repeated=len(paths) - unseen - pairs, originals=len(index),
                cohorts=items, totals=totals, input_locations=index, limitation=LIMIT)


def _examples(fixed: Row) -> list[str]:
    lines = []
    for role, evidence in sorted(fixed.items()):
        for example in evidence["examples"]:
            for swap in example["failed_swaps"]:
                checks = ", ".join(swap["failed_checks"])
                issues = ", ".join(swap["gates"])
                workflow = f"Workflow issues include {issues}" if issues else "Workflow clear"
                lines.append(f"  #{swap['file']} {swap['cell']} failed {checks}. {workflow}.")
            for choice in example["references"]:
                passing = choice["passing_swaps"]
                cells = " and ".join(f"#{v['file']} {v['cell']}" for v in passing)
                clear = sum(not v["gates"] for v in passing)
                lines.append(f"    Fixed {role} {choice['reference'][:12]} passed code in {cells}. "
                             f"Workflow clear {clear}/{len(passing)}.")
            more = example["choices"] - len(example["references"])
            if more:
                lines.append(f"    {more} more reference choices.")
        omitted = evidence["shared_reference"] - len(evidence["examples"])
        if omitted:
            lines.append(f"  {omitted} more failing pairs with a fixed {role}.")
    return lines


def display(result: Row) -> str:
    totals = result["totals"]
    lines = [f"{result['pairs']} pairs from {result['originals']} distinct original inputs. "
             f"{result['repeated']} repeated comparisons. {result['unmeasured']} unmeasured files.",
             f"{totals['swaps']} swaps. {totals['code_pass']} passed code checks. "
             f"{totals['workflow_clear']} had no workflow issue. {totals['both']} cleared both."]
    mixed = [g for g in result["cohorts"] if g["code_varies"]]
    same = sum(g["gate_patterns"] == 1 for g in mixed)
    lines.append(f"Code outcomes differed in {len(mixed)} cohorts. Gate lists stayed constant in {same} of those.")
    for group in sorted(result["cohorts"], key=lambda g: (g["task"], g["workflow"], g["cohort"])):
        ref = group["reference_check"]
        fixed = ", ".join(f"{k}={v['shared_reference']}" for k, v in sorted(ref["fixed_role"].items()))
        lines.append(f"{group['task']} / {group['workflow']} / {group['cohort'][:8]}   "
                     f"code {group['code_pass']}/{group['swaps']}   "
                     f"workflow clear {group['workflow_clear']}/{group['swaps']}   "
                     f"gate patterns {group['gate_patterns']}   "
                     f"failing pairs with a shared working reference {ref['shared_reference']}   fixed role {fixed}")
        details = _examples(ref["fixed_role"])
        if details:
            seats = ", ".join(group["seats"])
            lines.append(f"  # is the 1-based input number. Swap letters follow role order ({seats}).")
            lines.extend(details)
    return "\n".join([*lines, LIMIT])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites partner-report",
                                     description="Compare saved partner-check JSON files without Docker.")
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not __debug__:
        parser.error("assertions required")
    try:
        report = summary(args.files)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        print("Invalid, oversized or conflicting partner receipts. No counts reported.", file=sys.stderr)
        return 2
    print(canon(report) if args.json else display(report))
    return 2 if report["unmeasured"] else 0


def run_dst(root: Path) -> None:
    from ._sim_partner_report import simulate

    simulate(root)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
