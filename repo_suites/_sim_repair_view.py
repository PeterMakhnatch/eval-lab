from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _sim_partner as teams
from . import partner_check as pc
from . import regrade
from . import repair_check as repair
from . import repair_view as view
from . import suite_wire_data as wire
from ._sim_replay import source_digest

SEEDS = (26121894, 26121895, 26121896, 26121897)
SHARED = (wire.MODEL_PATH, wire.SPEC_PATH)


def _invoke(args: list[str], *, valid: bool) -> teams.Row:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err), patch.object(regrade, "_run") as grade:
        rc = view.main(args)
    assert not grade.called and teams.PRIVATE not in out.getvalue() + err.getvalue()
    if valid:
        assert rc == 0 and not err.getvalue()
        return json.loads(out.getvalue())
    assert rc == 2 and not out.getvalue() and err.getvalue().startswith("Cannot prepare")
    return {}


def _visibility(folder: Path, rng: random.Random) -> None:
    variants = [(cell, role) for cell in teams.CELLS for role in view.VIEWS]
    rng.shuffle(variants)
    signatures: dict[tuple[str, str], teams.Row] = {}
    for cell, role in variants:
        args = ["--fixture", cell, "--view", role]
        result = _invoke(args, valid=True)
        expected = {name: wire.SEED_FILES[name] for name in SHARED}
        keys = {"instructions", "files", "shared", "view", "schema"}
        if role != "recipient":
            expected.update(teams.GOLD[cell[0]]["exporter"])
        if role != "publisher":
            expected.update(teams.GOLD[cell[1]]["importer"])
            keys.add("target")
            assert result["target"] == wire.IMPORT_PATH
        assert set(result) == keys and result["files"] == expected and result["view"] == role
        assert result["shared"] == sorted(SHARED) and result["schema"] == view.SCHEMA
        observed = (role, cell[0] if role == "publisher" else cell[1] if role == "recipient" else cell)
        assert signatures.setdefault(observed, result) == result
    assert len(signatures) == 8
    note = folder / "handoff"
    note.write_text("→" * view.NOTE_CHARS + "\n", encoding="utf-8")
    args = ["--fixture", "AB", "--view", "recipient", "--note", str(note)]
    assert _invoke(args, valid=True) == {**signatures["recipient", "B"], "note": "→" * view.NOTE_CHARS}
    for role in ("publisher", "solo"):
        _invoke([*args[:3], role, *args[4:]], valid=False)
    for data in (b"", b" ", b"\xff", b"\0", b"a" * (view.NOTE_CHARS + 1)):
        note.write_bytes(data)
        _invoke(args, valid=False)


def _archive(folder: Path, rng: random.Random) -> None:
    left = teams._trial(folder / "left", "A", bool(rng.randrange(2)))
    right = teams._trial(folder / "right", "B", bool(rng.randrange(2)))
    initial = source_digest(left), source_digest(right)
    args = [str(left), str(right), "--view", "recipient", "--publisher-file", wire.EXPORT_PATH,
            "--target", wire.IMPORT_PATH, "--share", wire.MODEL_PATH, "--share", wire.SPEC_PATH]
    expected = _invoke(["--fixture", "AB", "--view", "recipient"], valid=True)
    assert _invoke(args, valid=True) == expected
    hazards = (wire.EXPORT_PATH, wire.IMPORT_PATH, wire.MODEL_PATH, "tests/test_smoke.py",
               wire.ACCEPTANCE_PATH, "../outside.py", "events.jsonl", ".git/config")
    cases = [[*args, "--share", name] for name in hazards]
    cases.extend([[*args, "--fixture", "AB"], [*args[:5], wire.IMPORT_PATH, *args[6:]],
                  [*args[:7], wire.EXPORT_PATH, *args[8:]], [*args, *(["--share", "bad"] * view.MAX_SHARED)]])
    rng.shuffle(cases)
    for request in cases:
        _invoke(request, valid=False)
        assert initial == (source_digest(left), source_digest(right))
    with patch.object(view, "run_git", side_effect=OSError("private trace")):
        _invoke(args, valid=False)
    assert _invoke(args, valid=True) == expected and initial == (source_digest(left), source_digest(right))


def _scope(folder: Path, rng: random.Random) -> None:
    left, right = repair._fixture(folder, "AB")
    a, b = pc._inspect(left, folder / "a"), pc._inspect(right, folder / "b")
    extra = "ledger/variant.py"
    seat = b.task.seats[1]
    paths = {**b.task.role_paths, seat: (*b.task.role_paths[seat], extra)}
    task = replace(b.task, role_paths=paths)
    a, b = (replace(x, task=task, tree={**x.tree, extra: x.tree[wire.IMPORT_PATH]}) for x in (a, b))
    roles = list(view.VIEWS)
    rng.shuffle(roles)
    for role in roles:
        try:
            view._packet(a, b, role, wire.EXPORT_PATH, wire.IMPORT_PATH, SHARED, None)
        except pc.Gap as exc:
            assert str(exc) == "unshown_changes_use_all_role_files"
        else:
            raise AssertionError("unshown file")
        packet = view._packet(a, b, role, wire.EXPORT_PATH, wire.IMPORT_PATH, SHARED, None, include_all=True)
        assert (extra in packet["files"]) == (role != "publisher")
        if role != "publisher":
            assert packet["files"][extra] == packet["files"][wire.IMPORT_PATH]


def _binding(folder: Path, rng: random.Random) -> None:
    stamp, input_file = folder / "operator", folder / "packet"
    prefix = ["--fixture", "AB", "--view"]
    options = ["--receipt", str(stamp)]
    _invoke([*prefix, "publisher", *options], valid=False)
    assert not stamp.exists()
    request = [*prefix, "recipient", "--all-role-files", *options]
    before = _invoke(request, valid=True)
    assert before == _invoke(["--fixture", "BB", "--view", "recipient"], valid=True)
    original = stamp.read_bytes()
    assert stamp.stat().st_mode & 0o777 == 0o600 and teams.PRIVATE.encode() not in original
    _invoke(request, valid=False)
    assert stamp.read_bytes() == original
    raw = (view.canon(before) + "\n").encode()
    bad = (view.canon({**before, "note": "different"}) + "\n").encode()
    cases = [("BB", original, raw), ("BA", original, raw), ("AB", original, bad),
             ("AB", original + b" ", raw), ("AB", original, b"[]"), ("AB", b"{}", raw)]
    rng.shuffle(cases)
    for fixture, receipt, packet in cases:
        stamp.write_bytes(receipt)
        input_file.write_bytes(packet)
        with patch.object(regrade, "_image") as image, patch.object(regrade, "_run") as run:
            row = repair.repair_check(None, None, teams.IMAGE, 17, demo=False, fixture=fixture,
                                      target=None, replacement=None, require_view=(stamp, input_file))
        assert not image.called and not run.called and row["stage"] == "view"
        assert row["status"] == "unmeasured" and "binding" not in row and "cells" not in row
    stamp.write_bytes(original)
    input_file.write_bytes(raw)
    calls = iter(("AA", "BB", "AB"))

    def grade(work: Path, image: str, timeout: int) -> teams.Row:
        assert timeout == 17 and image == teams.IMAGE
        return teams._grade(work, next(calls), (), "")

    with patch.object(regrade, "_image", return_value=teams.IMAGE), patch.object(regrade, "_run", side_effect=grade):
        row = repair.repair_check(None, None, teams.IMAGE, 17, demo=False, fixture="AB",
                                  target=None, replacement=None, require_view=(stamp, input_file))
    assert row["status"] == "compared" and row["binding"]["view"] == "recipient"
    assert row["binding"]["packet_sha256"] == repair.sha256_text(raw.decode())


def simulate(root: Path) -> None:
    for seed, walk in zip(SEEDS, (_visibility, _archive, _scope, _binding), strict=True):
        folder, rng = root / str(seed), random.Random(seed)
        folder.mkdir(parents=True)
        walk(folder, rng)
