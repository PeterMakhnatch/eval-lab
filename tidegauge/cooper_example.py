from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from tidegauge.commands import cooperbench as cb

_CASE = "dottxt_ai_outlines_task/1655/f5_f7"
_RELEASE = "7348f4baa12d53c2c2d537943e7846ff8587e411"
_BASE = f"https://huggingface.co/datasets/CooperBench/team-coop/blob/{_RELEASE}"
_RUNS = (
    ("cmp-full-team", "conflicts", "solo-agent1",
     "a15a9147eea6c0cf195ddbf32bb42e5d36e66c4509c73491d16ae8de834ab55a"),
    ("cmp-full-team-noproto", "clean", "naive",
     "b436ff3fe86d2920060994860e188b41d29fc77de5e2d8cce6dfedc4128a1104"),
)


def example() -> dict[str, Any]:
    sources = []
    with TemporaryDirectory(prefix="cooper-example-") as temp:
        root = Path(temp)
        for name, status, strategy, digest in _RUNS:
            path = Path(name, "coop", _CASE, "eval.json")
            receipt = {
                "correct": True, "score": 1.0, "eval": "pass", "verified": True,
                "eval_source": "cooperbench_held_out_tests", "both_passed": True, "error": None,
                "feature1": dict(feature_id=5, passed=True, exit_code=0, tests_passed=76, tests_failed=0),
                "feature2": dict(feature_id=7, passed=True, exit_code=0, tests_passed=84, tests_failed=0),
                "apply_status": dict(agent1="applied", agent2="applied"),
                "merge": dict(status=status, strategy=strategy),
            }
            (root / path).parent.mkdir(parents=True)
            (root / path).write_text(json.dumps(receipt, sort_keys=True), encoding="utf-8")
            sources.append(dict(url=f"{_BASE}/{path.as_posix()}", sha256=digest, tests_passed=[76, 84]))
        report = cb.build(root / _RUNS[0][0], root / _RUNS[1][0])
    assert report["comparison"]["pass_to_pass"] == 1
    report["example"] = {
        "case_id": _CASE,
        "sources": sources,
        "note": "Source hashes cover the original public receipts. The reader hashes reduced copies "
                "without test output, diff or timestamp. This example does not rerun the tests.",
    }
    return report
