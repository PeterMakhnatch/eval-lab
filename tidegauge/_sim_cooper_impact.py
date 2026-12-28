from __future__ import annotations

from collections import Counter
from random import Random
from typing import Any

from tidegauge import _cooper_impact
from tidegauge.commands import cooperbench as cb

Row = dict[str, Any]


def _sample(rng: Random, pattern: str) -> tuple[Row, Row]:
    left: list[Row] = []
    right: list[Row] = []
    for idx in rng.sample(range(20), 20):
        k = idx if pattern != "one" else 0
        x, y = rng.choices(cb.OUTCOMES, weights=[6, 6, 1, 1, 1], k=2)
        if pattern == "reversal":
            x, y = (("fail", "pass") if idx < 8 else ("pass", "fail") if idx < 11 else ("pass", "pass"))
            k = 0 if idx < 8 else 12
        if pattern == "tie":
            x, y = ("pass", "fail") if idx % 2 else ("fail", "pass")
        if pattern == "empty":
            x = "unmeasured"
        key = f"repo{k // 10}_task/{k // 4}/f1_f{idx + 2}"
        left.append(dict(case_id=key, outcome=x, method="unknown"))
        if pattern != "disjoint" and not (pattern == "random" and idx % 6 == 0):
            right.append(dict(case_id=key, outcome=y, method="unknown"))
    rng.shuffle(right)
    return dict(cases=len(left), records=left), dict(cases=len(right), records=right)


def _check(first: Row, second: Row, pattern: str) -> None:
    report = dict(comparison=cb._comparison(first, second), runs=[first, second])
    impact = _cooper_impact.build(report)
    a, b = ({r["case_id"]: r["outcome"] for r in arm["records"]} for arm in (first, second))
    common = set(a) & set(b)
    measured = {k for k in common if a[k] in cb.OUTCOMES[:2] and b[k] in cb.OUTCOMES[:2]}
    delta = {k: int(b[k] == "pass") - int(a[k] == "pass") for k in measured}
    expected = {k for k in common if k not in measured or delta[k]}
    assert Counter(r["case_id"] for r in impact["records"]) == Counter(expected)
    for group, depth in (("repositories", 2), ("tasks", 1)):
        rows = impact[group]
        assert len(rows) == len({k.rsplit("/", depth)[0] for k in common})
        if pattern == "reversal":
            assert sum(g["reverses"] for g in rows) == 1
        for row in rows:
            inside = {k for k in common if k.startswith(row["name"] + "/")}
            omitted = measured - inside
            diff = sum(delta[k] for k in omitted)
            assert row["remaining"] == len(omitted) and row["net_without"] == (diff if omitted else None)
            assert row["reverses"] == (diff * sum(delta.values()) < 0)
            assert row["excluded"] == len(inside - measured)
            if pattern in ("tie", "one", "empty"):
                assert not row["reverses"]
    assert bool(_cooper_impact.html(impact)) == bool(common)
    if pattern == "reversal":
        row = next(r for r in first["records"] if delta[r["case_id"]] == 1)
        row["disk_full_slots"] = [1, 2]
        screened = _cooper_impact.build(report)
        assert screened["disk_full"]["flagged_pairs"] == 1
        assert screened["disk_full"]["net"] == sum(delta.values()) - 1
        assert "Disk space errors" in _cooper_impact.warning(screened)
        del row["disk_full_slots"]


def run_checks(seed: int) -> None:
    rng = Random(seed)
    _setups(rng)
    for pattern in ("random", "reversal", "tie", "empty", "one", "disjoint"):
        first, second = _sample(rng, pattern)
        _check(first, second, pattern)
        _check(second, first, pattern)


def _setups(rng: Random) -> None:
    from tidegauge._sim_cooperbench import _record

    install = rng.choice(("Failed to download", "Failed to install"))
    write = rng.choice(("failed to create directory", "failed to flush file", "failed to write to file"))
    message = "No space left on device (os error 28)"
    lines = ["Feature patch applied successfully.", "Test patch applied successfully.",
             "Installing dependencies...", "Syncing from uv.lock...", install, write, message, "Cleaning up repository..."]
    separator = rng.choice((" ", "\n", "  \r\n  "))
    text = separator.join(lines).replace(message, separator.join(message.split()))
    blocked = _record(42, "failed", [1, 3])
    for label in ("feature1", "feature2"):
        blocked[label].update(test_output=text, exit_code=rng.choice((1, 2)), tests_failed=0)
    assert _cooper_impact.blocked(blocked, "fail") == [1, 2]
    blocked["feature2"] = _record(42, "merged", [1, 3])["feature2"]
    assert _cooper_impact.blocked(blocked, "fail") == [1]
    for kind in ("pass", "inconsistent", "error", "unmeasured"):
        assert _cooper_impact.blocked(blocked, kind) == []
    errors = [text + "\nRunning tests...", "test session starts " + text, text + "::test_fault", text + text,
              text.replace(install, "Done"), text.replace(write, "unrelated"), text.replace("Cleaning up", "exit"),
              text.replace("Feature patch applied successfully.", "error: No valid patches in input"),
              text.replace("Test patch applied successfully.", "test patch failed"), " ".join(reversed(lines))]
    for log in errors:
        row = dict(blocked, feature1=dict(blocked["feature1"], test_output=log))
        assert not _cooper_impact.blocked(row, "fail")
    for field in (dict(exit_code=128), dict(tests_passed=1), dict(tests_failed=1), dict(test_output=None)):
        row = dict(blocked, feature1={**blocked["feature1"], **field})
        assert not _cooper_impact.blocked(row, "fail")
    bad = _record(42, "failed", [1, 3])["feature2"]
    assert not _cooper_impact.blocked(dict(blocked, feature2=bad), "fail")
