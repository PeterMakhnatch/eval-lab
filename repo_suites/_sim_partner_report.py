from __future__ import annotations

import io
import json
import random
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from pathlib import Path

from . import _sim_partner as source
from . import partner_report as report
from .rt_common import canon, sha256_text

Row = report.Row
SEEDS = (2026121887, 2026121889, 2026121891)


def edge(base: Row, one: str, two: str) -> Row:
    assert one != two
    record = deepcopy(base)
    record["cross_passes"], record["reason"] = 2, "both"
    for key, tag in (("AA", one), ("BB", two), ("AB", one + two), ("BA", two + one)):
        cell = record["cells"][key]
        cell["tree_sha256"] = sha256_text("tree" + tag)
        cell["event_head"] = sha256_text("events" + tag)
        cell["summary_sha256"] = sha256_text("summary" + tag)
        for name in sorted(report.FILES - {"task.json"}):
            cell["files_sha256"][name] = sha256_text(name + tag)
        cell["passed"], cell["gates"], cell["checks"]["wire"] = True, [], True
    return record


def check_cycle(folder: Path, base: Row, rng: random.Random) -> tuple[list[str], Row]:
    a, b, c = rng.sample(["east", "west", "north", "south"], 3)
    broken = edge(base, a, b)
    broken["cross_passes"], broken["reason"] = 1, "one"
    broken["cells"]["AB"]["passed"] = broken["cells"]["AB"]["checks"]["wire"] = False
    peers = [broken, edge(base, a, c), edge(base, c, b), edge(base, c, a)]
    rng.shuffle(peers)
    paths: list[str] = []
    for i, peer in enumerate(peers):
        p = folder / f"swap-{i}.json"
        p.write_text(canon(peer))
        paths.append(str(p))
        partial = report.summary([Path(k) for k in paths])
        assert partial["pairs"] + partial["repeated"] == i + 1
        assert partial["totals"]["swaps"] == 2 * partial["pairs"]
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert report.main([*paths, "--json"]) == 0
    result = json.loads(buf.getvalue())
    assert result["repeated"] == 1 and result["pairs"] == result["originals"] == 3
    assert result["totals"] == dict(swaps=6, code_pass=5, workflow_clear=6, both=5)
    only, = result["cohorts"]
    assert only["gate_patterns"] == 1 and only["code_varies"]
    refs = only["reference_check"]
    assert refs["shared_reference"] == refs["failing_pairs"] == len(refs["examples"]) == 1
    example = refs["examples"][0]
    assert example["choices"] == 1
    assert peers[example["failed_file"] - 1] == broken
    assert len({example[k] for k in ("failed_file", "left_file", "right_file")}) == 3
    assert str(folder) not in buf.getvalue()
    return paths, broken


def failures(folder: Path, paths: list[str], broken: Row, rng: random.Random) -> None:
    path = folder / "last.json"
    invalid = [b"{", b'{"status":1,"status":2}', b"0" * (report.MAX_BYTES + 1)]
    for key, field, value in (("AB", "passed", True), ("AA", "gates", ["issue"]),
                              ("BA", "runtime", []), ("AA", "event_head", "2" * 64),
                              ("BB", "tree_sha256", "0" * 64), ("AB", "gates", ["new_issue"])):
        change = deepcopy(broken)
        change["cells"][key][field] = value
        invalid.append(canon(change).encode())
    rng.shuffle(invalid)
    for blob in invalid:
        path.write_bytes(blob)
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            assert report.main([*paths, str(path)]) == 2
        assert not output.getvalue() and "No counts" in error.getvalue()
    path.write_text(canon(dict(schema=report.partners.SCHEMA, status="unmeasured")))
    output = io.StringIO()
    with redirect_stdout(output):
        assert report.main([str(path), *paths]) == 2
    assert "1 unmeasured" in output.getvalue()


def check_fixed(folder: Path, base: Row) -> None:
    records = [edge(base, "x", "y"), edge(base, "x", "ref"), edge(base, "y", "ref")]
    paths = []
    for number, data in enumerate(records):
        data["cells"]["BA"]["passed"] = data["cells"]["BA"]["checks"]["wire"] = False
        data["cross_passes"], data["reason"] = 1, "one"
        if not number:
            data["cells"]["AB"]["passed"] = data["cells"]["AB"]["checks"]["wire"] = False
            data["cross_passes"], data["reason"] = 0, "neither"
        path = folder / f"fixed-{number}.json"
        path.write_text(canon(data))
        paths.append(path)
    result = report.summary(list(reversed(paths)))
    group, = result["cohorts"]
    first, second = base["seats"]
    ref = group["reference_check"]
    assert ref["shared_reference"] == ref["fixed_role"][first]["shared_reference"] == 0
    assert ref["fixed_role"][second]["shared_reference"] == 1
    witness, = ref["fixed_role"][second]["examples"]
    assert witness["failed_file"] == 3 and {witness["left_file"], witness["right_file"]} == {1, 2}
    assert second + "=1" in report.display(result)


def simulate(root: Path) -> None:
    left = source._trial(root / "left", "A", True)
    right = source._trial(root / "right", "B", False)
    base = source._run(left, right, ("BA",))
    check_fixed(root, base)
    path = root / "source.json"
    path.write_text(canon(base))
    assert report.summary([path])["totals"] == dict(swaps=2, code_pass=1, workflow_clear=1, both=1)
    for seed in SEEDS:
        rng = random.Random(seed)
        folder = root / str(seed)
        folder.mkdir()
        paths, broken = check_cycle(folder, base, rng)
        failures(folder, paths, broken, rng)
        changed = deepcopy(broken)
        changed["image"] = "sha256:" + "8" * 64
        path.write_text(canon(changed))
        group = report.summary([path, *(Path(p) for p in paths)])
        assert len(group["cohorts"]) == 2 and group["pairs"] == 4 and group["originals"] == 3
        assert sum(g["reference_check"]["shared_reference"] for g in group["cohorts"]) == 1
