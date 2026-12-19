from __future__ import annotations

import json
import random
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _sim_partner as teams
from . import regrade
from . import repair_check as repair
from ._sim_replay import source_digest

SEEDS = (26121892, 26121893)
TARGET, CODE = next(iter(teams.GOLD["A"][teams.TASK.seats[1]].items()))


def _case(left: Path, right: Path, repair_file: Path, fault: str) -> None:
    both = fault in ("same", "regress", "intact")
    candidate = fault in ("repair", "still", "same", "regress", "noop", "timeout", "drift", "redacted")
    order = (["AA", "AA"] if both else ["AA", "BB", "AB"])
    if candidate and fault not in ("noop", "same"):
        order.append("AB" if both else "AA")
    expected = {"repair": "repaired", "keep": "still_failing", "still": "passing_edit",
                "same": "preserved", "regress": "regressed", "noop": "still_failing", "drift": "runtime_drift",
                "timeout": "timeout", "redacted": "invalid_gate_list", "control": "control_failed",
                "intact": "preserved", "compatible": "preserved"}
    calls = []
    if candidate:
        code = next(iter(teams.GOLD["B"][teams.TASK.seats[1]].values())) if fault in ("noop", "regress") else CODE
        repair_file.write_text(code, encoding="utf-8")

    def grade(work: Path, image: str, timeout: int) -> teams.Row:
        assert image == teams.IMAGE and timeout == 17 and len(calls) < len(order)
        key = order[len(calls)]
        calls.append(teams._tree(work, key))
        bad = {"drift": "runtime", "timeout": "timeout", "redacted": "missing_gates"}
        issue = bad.get(fault, "") if len(calls) == len(order) else ""
        if fault == "control" and len(calls) == 1:
            issue = "control"
        return teams._grade(work, key, ("AB",) if fault in ("still", "compatible") else (), issue)

    args = [str(left), str(left if both else right), "--image", teams.IMAGE, "--timeout", "17", "--json"]
    if candidate:
        args.extend(["--target", TARGET, "--replacement", str(repair_file)])
    out = StringIO()
    with (patch.object(regrade, "_image", return_value=teams.IMAGE), patch.object(regrade, "_run", side_effect=grade),
          redirect_stdout(out)):
        exit_code = repair.main(args)
    row = json.loads(out.getvalue())
    assert row["reason"] == expected[fault], (fault, row)
    assert teams.PRIVATE not in out.getvalue() and CODE not in out.getvalue() and str(repair_file) not in out.getvalue()
    measured = fault not in ("drift", "timeout", "redacted", "control")
    assert measured == (row["status"] == "compared") == (exit_code == 0)
    text = repair._text(row)
    assert str(repair_file) not in text and CODE not in text
    if measured:
        assert row["same_source"] is both and (row["replacement_sha256"] is not None) is candidate
        assert ("same recording" in text) is both and ("crossed recordings" in text) is not both
        assert ("replacement supplied" in text) is candidate and ("no replacement" in text) is not candidate
        if candidate:
            assert row["replacement_sha256"] not in text
        cells = row["cells"]
        assert cells["AA"]["passed"] and cells["BB"]["passed"]
        assert row["changed"] == (cells["before"]["tree_sha256"] != cells["after"]["tree_sha256"])
        assert cells["after"]["tree_sha256"] == calls[-1] and len(calls) == len(order)
        if fault == "still":
            assert cells["before"]["passed"] and cells["before"]["gates"]
    else:
        assert "Inputs" not in text and "Unmeasured" in text
        assert "cells" not in row and "changed" not in row and "replacement_sha256" not in row


def _reject(left: Path, right: Path, source: Path) -> None:
    first = next(iter(teams.GOLD["A"][teams.TASK.seats[0]]))
    source.write_text(CODE, encoding="utf-8")
    link = source.with_name("symbolic")
    link.symlink_to(source)
    with patch.object(regrade, "_image") as image, patch.object(regrade, "_run") as run:
        for target, candidate in ((first, source), ("tests/acceptance.py", source), ("../" + TARGET, source),
                                  ("missing.py", source), (TARGET, link), (None, source), (TARGET, None)):
            result = repair.repair_check(left, right, teams.IMAGE, 30, demo=False, target=target, replacement=candidate)
            assert result["status"] == "unmeasured" and "cells" not in result
            assert "target" not in result and "replacement_sha256" not in result
        assert not image.called and not run.called


def simulate(root: Path) -> None:
    faults = ["repair", "keep", "same", "regress", "still", "noop", "drift", "timeout", "redacted", "control"]
    faults += ["intact", "compatible"]
    for index, seed in enumerate(SEEDS):
        rng = random.Random(seed)
        folder = root / str(seed)
        left = teams._trial(folder / "left", "A", bool(index))
        right = teams._trial(folder / "right", "B", not index)
        before = source_digest(left), source_digest(right)
        _reject(left, right, folder / "replacement")
        selected = faults[index::2]
        rng.shuffle(selected)
        for fault in selected:
            _case(left, right, folder / "response", fault)
            assert before == (source_digest(left), source_digest(right))
