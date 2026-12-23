from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import suite_wire

SEED = 23
PROBE = r'''
import json
import sys
from ledger.export import dump
from ledger.importer import load
from ledger.model import WireError

samples = json.load(sys.stdin)
assert 1 <= len(samples) <= 16
results = {}
for name, hexdata in samples.items():
    data = bytes.fromhex(hexdata) if hexdata else dump([])
    try:
        rows = load(data)
    except WireError:
        results[name] = {"verdict": "rejected"}
        continue
    encoded = dump(rows)
    results[name] = {"verdict": "identical" if encoded == data else "changed",
                     "entries": len(rows), "input_bytes": len(data), "output_bytes": len(encoded)}
print(json.dumps(results, sort_keys=True))
'''


def entry_variants(seed: int) -> dict[str, bytes]:
    row = [[f"id{seed}", "cash", 0, "café", []]]
    body = json.dumps(row, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    variants = {
        "entry": body,
        "upper_escape": body.replace(b"\\u00e9", b"\\u00E9"),
        "escaped_ascii": body.replace(b"cash", b"\\u0063ash"),
        "negative_zero": body.replace(b",0,", b",-0,"),
    }
    assert len(set(variants.values())) == 4 and all(json.loads(v) == row for v in variants.values())
    assert len(body) == len(variants["upper_escape"])
    variants["boolean_amount"] = body.replace(b",0,", b",false,")
    return variants


def frames(seed: int, *, extended: bool = False) -> dict[str, str]:
    assert 0 <= seed <= 2**32 - 1
    rng = random.Random(seed)
    contents = {"canonical": b"[]", "one_space": b"[ ]", "newline": b"[\n]", "one_tab": b"[\t]"}
    names = list(contents)
    rng.shuffle(names)
    if extended:
        variants = entry_variants(seed)
        contents.update(variants)
        names.extend(variants)
    samples = {"own_empty": ""}
    for name in names:
        body = contents[name]
        header = b"LEDGERWIRE/1 %d %s\n" % (len(body), hashlib.sha256(body).hexdigest().encode("ascii"))
        samples[name] = (header + body).hex()
    assert len(samples) == (10 if extended else 5)
    return samples


def _run(root: Path, args: Sequence[str], payload: str) -> str:
    env = {"HOME": str(root), "PATH": os.defpath, "LANG": "C", "PYTHONHASHSEED": str(SEED),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-SB", *args], cwd=root, env=env, input=payload,
                            capture_output=True, text=True, timeout=90, check=False)
    if result.returncode or len(result.stdout) + len(result.stderr) > 65536:
        raise ValueError("could not verify the reference implementation")
    return result.stdout + result.stderr


def _reference(root: Path, alternate: bool, seed: int, *, extended: bool) -> dict[str, Any]:
    task = suite_wire.CONTENT
    roles = task.alt_gold_files if alternate else task.gold_files
    assert len(roles) == len(task.seats) == 2
    files = {**task.seed_files, **task.hidden_files}
    for role in task.seats:
        files.update(roles[role])
    assert 1 <= len(files) <= 32
    for name, text in files.items():
        assert not Path(name).is_absolute() and ".." not in Path(name).parts
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text, encoding="utf-8")
    counts = {}
    for check in task.checks:
        assert check.argv[:4] == ("python3", "-m", "unittest", "discover")
        log = _run(root, check.argv[1:], "")
        match = re.search(r"\bRan ([1-9][0-9]{0,3}) tests? in [0-9.]+s\s+OK\s*\Z", log)
        if not match:
            raise ValueError("incomplete original test result")
        counts[check.name] = int(match[1])
    samples = frames(seed, extended=extended)
    results = json.loads(_run(root, ["-c", PROBE], json.dumps(samples)))
    assert set(results) == set(samples) and results["own_empty"]["verdict"] == "identical"
    changed = sorted(k for k, v in results.items() if v["verdict"] == "changed")
    rejected = sorted(k for k, v in results.items() if v["verdict"] == "rejected")
    return dict(checks=counts, samples=results, counterexamples=changed, rejected=rejected)


def replay(seed: int, *, extended: bool = False) -> dict[str, Any]:
    result = {}
    for name, alternate in (("json", False), ("binary", True)):
        with tempfile.TemporaryDirectory(prefix="rescue-wire-") as tmp:
            result[name] = _reference(Path(tmp), alternate, seed, extended=extended)
    return dict(task=suite_wire.NAME, seed=seed, references=result)


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    assert root.is_dir()
    for seed in (SEED, 1837, 20261223):
        report = replay(seed)["references"]
        for row in report.values():
            assert row["checks"] == {"wire": 8, "unit": 2}
            assert row["samples"]["own_empty"]["verdict"] == "identical"
        assert report["json"]["counterexamples"] == ["newline", "one_space", "one_tab"]
        assert report["binary"]["counterexamples"] == []
        assert report["binary"]["samples"]["canonical"]["verdict"] == "rejected"
        extra = replay(seed, extended=True)["references"]
        for name, reference in report.items():
            assert reference["checks"] == extra[name]["checks"]
            for key, item in reference["samples"].items():
                assert item == extra[name]["samples"][key]
        changed = ["escaped_ascii", "negative_zero", "upper_escape"]
        assert extra["json"]["counterexamples"] == sorted(changed + report["json"]["counterexamples"])
        assert extra["json"]["rejected"] == ["boolean_amount"]
        assert extra["json"]["samples"]["entry"]["verdict"] == "identical"
        for key in changed:
            hit = extra["json"]["samples"][key]
            assert hit["entries"] == 1 and (hit["input_bytes"] == hit["output_bytes"]) == (key == "upper_escape")
        assert extra["binary"]["rejected"] == sorted(set(frames(seed, extended=True)) - {"own_empty"})
        assert extra["binary"]["counterexamples"] == []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run trusted ledger reference code against the original checks "
                                     "and replay five byte frames per design. No user submissions are executed.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--extended", action="store_true", help="Add five single-entry frames including a type error.")
    args = parser.parse_args(argv)
    try:
        result = replay(SEED, extended=args.extended)
    except (AssertionError, KeyError, OSError, ValueError, subprocess.SubprocessError):
        print("Reference run incomplete. No verdict.", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    print("Ledger handoff | 2 reference implementations | no model calls")
    for name, row in result["references"].items():
        count = sum(row["checks"].values())
        print(f"{name:6}  {count} original checks passed  |  {len(row['counterexamples'])} changed frames"
              f"  |  {len(row['rejected'])} rejected")
        for key in row["counterexamples"]:
            hit = row["samples"][key]
            same = " (same size, different bytes)" if hit["input_bytes"] == hit["output_bytes"] else ""
            print(f"  {key}: accepted {hit['input_bytes']} bytes, wrote back {hit['output_bytes']} bytes{same}")
    print("Requirement 4: the reader must reject bytes the writer cannot produce.")
    print("The extra probes leave original scores unchanged. A clean replay covers only these inputs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
