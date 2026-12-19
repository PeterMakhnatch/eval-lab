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
    for key in ("AB", "BA"):
        swap, kept = record["cells"][key], record["cells"][key[0] * 2]
        swap["summary_sha256"] = kept["summary_sha256"]
        swap["files_sha256"]["reward.json"] = kept["files_sha256"]["reward.json"]
    return record


def reverse(row: Row) -> Row:
    flipped = deepcopy(row)
    flipped["cells"] = {k.translate(str.maketrans("AB", "BA")): v for k, v in flipped["cells"].items()}
    return flipped


def check_receipt(peers: list[Row], swap: Row, passed: bool) -> None:
    assert 1 <= swap["file"] <= len(peers) and swap["cell"] in ("AB", "BA")
    peer = peers[swap["file"] - 1]
    item = peer["cells"][swap["cell"]]
    assert item["passed"] is passed and swap["gates"] == sorted(item["gates"])
    assert swap["failed_checks"] == sorted(k for k, ok in item["checks"].items() if not ok)
    originals = [peer["cells"][letter * 2]["files_sha256"] for letter in swap["cell"]]
    ids = [sha256_text(canon(files)) for files in originals]
    assert swap["roles"] == dict(zip(peer["seats"], ids, strict=True))


def check_evidence(group: Row, peers: list[Row]) -> None:
    ref = group["reference_check"]
    for role, evidence in [(None, ref), *ref["fixed_role"].items()]:
        assert len(evidence["examples"]) == min(report.MAX_EXAMPLES, evidence["shared_reference"])
        for example in evidence["examples"]:
            a, b = example["left"], example["right"]
            assert 1 <= len(example["failed_swaps"]) <= 2
            for swap in example["failed_swaps"]:
                check_receipt(peers, swap, False)
                assert swap["file"] == example["failed_file"] and set(swap["roles"].values()) == {a, b}
            choices = example["references"]
            assert len(choices) == min(report.MAX_REFERENCES, example["choices"])
            assert [v["reference"] for v in choices] == sorted({v["reference"] for v in choices})
            assert choices[0]["reference"] == example["reference"]
            for choice in choices:
                c = choice["reference"]
                required = {(r, team) for r in group["seats"] if not role or role == r for team in (a, b)}
                for swap in choice["passing_swaps"]:
                    check_receipt(peers, swap, True)
                    fixed, = [k for k, v in swap["roles"].items() if v == c]
                    partner, = set(swap["roles"].values()) - {c}
                    required.remove((fixed, partner))
                    if c == example["reference"]:
                        assert swap["file"] == example["left_file" if partner == a else "right_file"]
                assert not required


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
    check_evidence(only, peers)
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
    transposed = deepcopy(broken)
    cells = transposed["cells"]
    cells["AB"], cells["BA"] = cells["BA"], cells["AB"]
    reward = deepcopy(broken)
    reward["cells"]["AB"]["files_sha256"]["reward.json"] = "7" * 64
    summary = deepcopy(broken)
    summary["cells"]["BA"]["summary_sha256"] = summary["cells"]["AA"]["summary_sha256"]
    for corrupt in (transposed, reward, summary):
        path.write_text(canon(corrupt))
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            assert report.main([str(path)]) == 2
        assert not output.getvalue() and "No counts" in error.getvalue()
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
    check_evidence(group, list(reversed(records)))
    first, second = base["seats"]
    ref = group["reference_check"]
    assert ref["shared_reference"] == ref["fixed_role"][first]["shared_reference"] == 0
    assert ref["fixed_role"][second]["shared_reference"] == 1
    witness, = ref["fixed_role"][second]["examples"]
    assert witness["failed_file"] == 3 and {witness["left_file"], witness["right_file"]} == {1, 2}
    assert second + "=1" in report.display(result)


def check_limits(folder: Path, base: Row, rng: random.Random) -> None:
    references = [f"r{i}" for i in range(report.MAX_REFERENCES + 1)]
    targets = [f"t{i}" for i in range(report.MAX_EXAMPLES + 1)]
    records = [edge(base, "x", name) for name in targets]
    for row in records:
        row["cross_passes"], row["reason"] = 1, "one"
        row["cells"]["BA"]["passed"] = row["cells"]["BA"]["checks"]["wire"] = False
        row["cells"]["BA"]["gates"] = ["stale_history"]
    for team in ["x", *targets]:
        for ref in references:
            row = edge(base, team, ref)
            row["cells"]["AB"]["gates"] = ["old_pin"]
            records.append(row)
    records = [reverse(r) if rng.getrandbits(1) else r for r in records]
    records.extend([reverse(records[0]), reverse(records[-1])])
    rng.shuffle(records)
    records.insert(0, dict(schema=report.partners.SCHEMA, status="unmeasured"))
    files = []
    for i, row in enumerate(records):
        path = folder / f"matrix-{i}.json"
        path.write_text(canon(row))
        files.append(path)
    result = report.summary(files)
    assert result["unmeasured"] == 1 and result["repeated"] == 2
    group, = result["cohorts"]
    check_evidence(group, records)
    ref = group["reference_check"]
    assert ref["shared_reference"] == ref["failing_pairs"] == len(targets)
    assert all(e["choices"] == len(references) for e in ref["examples"])
    text = report.display(result)
    assert "1 more failing" in text and "1 more reference" in text
    assert "failed wire. Workflow issues include stale_history" in text and "Workflow clear 0/2" in text
    assert str(folder) not in text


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
        check_limits(folder, base, rng)
        changed = deepcopy(broken)
        changed["image"] = "sha256:" + "8" * 64
        path.write_text(canon(changed))
        group = report.summary([path, *(Path(p) for p in paths)])
        assert len(group["cohorts"]) == 2 and group["pairs"] == 4 and group["originals"] == 3
        assert sum(g["reference_check"]["shared_reference"] for g in group["cohorts"]) == 1
