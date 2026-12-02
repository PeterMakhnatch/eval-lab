from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from itertools import islice
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from muster import cli
from muster.commands import card as card_command
from muster.lab import card, cardfile, finding, parity, toy
from muster.model import InputError
from muster.sim_fixture import Run

VERIFY_SEEDS = (0, 17)
JOBS_SEED = 17
POLICY_SEEDS = (0, 17)
PARITY_SEED = 0
_STALE_FILES = 7
_JOB_FAMILIES = (("toy", 0), ("toy:grader_at_least", 1), ("toy:trap_no_bite", 1))
_VERIFY_KEYS = {"family", "ok", "stale", "episodes", "reason"}


@contextmanager
def _workspace(sim: Run, step: str) -> Iterator[Path]:
    with TemporaryDirectory(prefix=f"muster-{step}-sim-") as folder:
        root = Path(folder).resolve()
        scratch = root / "scratch"
        scratch.mkdir()
        with patch.object(tempfile, "tempdir", str(scratch)), patch.dict(os.environ, TMPDIR=str(scratch)):
            try:
                yield root
            finally:
                sim.require(step, "no-leaked-scratch", not any(scratch.iterdir()))
    sim.require(step, "workspace-removed", not os.path.lexists(root))


def _card_args(seed: int) -> tuple[str, ...]:
    return ("--schedules", "3", "--worst", "4", "--instances", "1", "--seed", str(seed))


def _card_command(path: Path, family: str, *args: str, json_output: bool = True) -> tuple[int, str]:
    parser = argparse.ArgumentParser()
    card_command.configure(parser)
    options = parser.parse_args([family, *args, *(["--json"] if json_output else [])])
    stdout = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
        status = card_command.run(options, card_path=path)
    return status, stdout.getvalue()


def _verify(sim: Run, path: Path, name: str, *, ok: bool, reason: str | None = None,
            stale: tuple[str, ...] = ()) -> dict:
    status, text = _card_command(path, "toy", "--verify")
    result = json.loads(text)
    valid = (set(result) == _VERIFY_KEYS and text.encode() == cardfile.canonical(result)
             and result["family"] == "toy" and result["ok"] is ok
             and status == int(not ok) and result["stale"] == list(stale))
    if ok:
        valid = valid and result["episodes"] > 0 and result["reason"] is None
    else:
        valid = valid and reason is not None and reason in (result["reason"] or "")
    sim.require("card-verify", name, valid, f"exit={status}; {result}")
    return result


def _verify_sources(sim: Run, path: Path, source: Path, original: bytes) -> None:
    sources = json.loads(original)["sources"]
    name = source.name
    sim.require("card-verify", "source-manifest",
                sources == {"status": "PASS", "files": {name: sha256(b"original").hexdigest()}})
    reduced = _verify(sim, path, "valid-json", ok=True)
    episodes = 2 * 7 * 2 * 3
    sim.require("card-verify", "reduced-toy-oracle", reduced == {
        "family": "toy", "ok": True, "episodes": episodes, "reason": None, "stale": [],
    }, str(reduced))
    status, text = _card_command(path, "toy", "--verify", json_output=False)
    expected = (f"toy: committed card matches 1 source files; "
                f"reduced card PASS ({episodes} episodes)\n")
    sim.require("card-verify", "valid-text", status == 0 and text == expected)
    sim.require("card-verify", "unchanged", path.read_bytes() == original)
    revised = json.loads(original)
    revised["sources"]["files"][name] = "0" * 64
    path.write_bytes(cardfile.canonical(revised))
    _verify(sim, path, "saved-digest", ok=False, reason="source files differ", stale=(name,))
    status, text = _card_command(path, "toy", "--verify", json_output=False)
    expected = (f"toy: source files differ; changed or missing: {name}; "
                "rebuild with: python -m muster card toy --write\n")
    sim.require("card-verify", "stale-text", status == 1 and text == expected)
    path.write_bytes(original)
    source.write_text("changed", encoding="utf-8")
    _verify(sim, path, "changed-source", ok=False, reason="source files differ", stale=(name,))
    source.unlink()
    _verify(sim, path, "missing-source", ok=False, reason="source files differ", stale=(name,))
    source.write_text("original", encoding="utf-8")


def _verify_manifest(sim: Run, path: Path, original: bytes) -> None:
    for key, value, reason in (
        ("ok", False, "committed card is not ok"),
        ("family", "wrong", "committed family differs"),
        ("conditions", "wrong", "committed conditions differs"),
        ("policies", "wrong", "committed policies differs"),
    ):
        revised = json.loads(original)
        revised[key] = value
        path.write_bytes(cardfile.canonical(revised))
        _verify(sim, path, f"saved-{key}", ok=False, reason=reason)
    path.unlink()
    _verify(sim, path, "missing-card", ok=False, reason="missing file")
    path.write_bytes(original)
    status, _ = _card_command(path, "toy", *_card_args(sim.seed), "--check")
    sim.require("card-verify", "full-check", status == 0)
    assert original.endswith(b"\n")
    path.write_bytes(original[:-1] + b" ")
    status, _ = _card_command(path, "toy", *_card_args(sim.seed), "--check")
    sim.require("card-verify", "full-check-byte-change", status == 1)
    revised = json.loads(original)
    revised["summary"]["episodes"] = -1
    damaged = cardfile.canonical(revised)
    path.write_bytes(damaged)
    status, _ = _card_command(path, "toy", *_card_args(sim.seed), "--check")
    sim.require("card-verify", "negative-count-full-check", status == 1 and path.read_bytes() == damaged)
    path.write_bytes(original)


def _verify_stale_bound(sim: Run, path: Path, adapter: SimpleNamespace, source: Path) -> None:
    extra = [source.parent / f"extra-{index}.py" for index in range(_STALE_FILES)]
    for item in extra:
        item.write_text("extra", encoding="utf-8")
    names = tuple(item.name for item in extra)
    with patch.object(adapter, "sources", return_value=[source, *extra]):
        _verify(sim, path, "all-stale-json", ok=False, reason="source files differ", stale=names)
        status, text = _card_command(path, "toy", "--verify", json_output=False)
        expected = (f"toy: source files differ; changed or missing: {', '.join(names[:5])}; "
                    "rebuild with: python -m muster card toy --write\n")
        sim.require("card-verify", "bounded-stale-text", status == 1 and text == expected)


def card_verify(sim: Run) -> None:
    with _workspace(sim, "card-verify") as directory, patch.object(card, "_ROOT", directory):
        path, source = directory / "card.json", directory / "source.py"
        source.write_text("original", encoding="utf-8")
        adapter = toy.family()
        adapter.sources = lambda: [source]
        with patch.object(finding, "adapter_for", return_value=adapter):
            with patch.object(card, "ProcessPoolExecutor", side_effect=AssertionError("pool used")):
                status, text = _card_command(path, "toy", *_card_args(sim.seed), "--write",
                                             "--jobs", "1")
            sim.require("card-verify", "serial-write",
                        status == 0 and path.read_bytes() == text.encode())
            original = path.read_bytes()
            with _workspace(sim, "card-replay") as replay, patch.object(card, "_ROOT", replay):
                (replay / source.name).write_bytes(source.read_bytes())
                with patch.object(adapter, "sources", return_value=[replay / source.name]):
                    status, text = _card_command(replay / path.name, "toy", *_card_args(sim.seed), "--write")
                sim.require("card-verify", "fresh-workspace-bytes", status == 0
                            and original == text.encode() == (replay / path.name).read_bytes())
            _verify_sources(sim, path, source, original)
            _source_models(sim, path, adapter, original)
            _malformed_cards(sim, path, original)
            _source_race(sim, adapter, path, source)
            _verify_manifest(sim, path, original)
            _verify_stale_bound(sim, path, adapter, source)
        bad = toy.family("grader_at_least")
        bad.sources = adapter.sources
        with patch.object(finding, "adapter_for", return_value=bad):
            _verify(sim, path, "reduced-fail", ok=False, reason="reduced card FAIL")
        _verify(sim, path, "no-source-hook", ok=False, reason="adapter has no sources hook")
        _card_refusals(sim, directory)


def _worker_error(sim: Run, path: Path) -> None:
    adapter = toy.family()
    policies = adapter.policies()
    adapter.policies = lambda: {"worker_missing": policies["idle"], **policies}
    parent_pid, adapter_for = os.getpid(), finding.adapter_for

    def parent_adapter(name: str):
        return adapter if os.getpid() == parent_pid else adapter_for(name)

    message = None
    with patch.object(finding, "adapter_for", side_effect=parent_adapter):
        try:
            _card_command(path, "toy", "--schedules", "0", "--worst", "0", "--instances", "1",
                          "--seed", str(sim.seed), "--jobs", "2", "--write")
        except InputError as error:
            message = str(error)
    sim.require("card-jobs", "worker-message", message == "lineup contains an unknown policy",
                str(message))
    sim.require("card-jobs", "worker-no-card", not path.exists())


def card_jobs(sim: Run) -> None:
    with _workspace(sim, "card-jobs") as directory:
        path = directory / "card.json"
        common = _card_args(sim.seed)
        for family, expected in _JOB_FAMILIES:
            serial, lhs = _card_command(path, family, *common, "--jobs", "1")
            parallel, rhs = _card_command(path, family, *common, "--jobs", "2")
            sim.require("card-jobs", f"{family}/status", serial == parallel == expected)
            sim.require("card-jobs", f"{family}/bytes", lhs == rhs and bool(lhs)
                        and lhs.encode() == cardfile.canonical(json.loads(lhs)))
        _worker_error(sim, path)


def _cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = cli.main(list(args))
        except SystemExit as error:
            assert type(error.code) is int
            status = error.code
    return status, stdout.getvalue(), stderr.getvalue()


def _card_refusals(sim: Run, root: Path) -> None:
    tasks, markdown = root / "tasks", root / "card.md"
    destination = tasks / "toy" / "card.json"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"saved card")
    markdown.write_bytes(b"saved markdown")
    cases = (
        ("../toy", "--write"), ("toy", "--verify"), ("toy", "--jobs", "-1", "--write"),
        ("toy", "--schedules", "-1", "--write"), ("toy", "--instances", "-1", "--write"),
        ("toy", "--worst", "-1", "--write"),
    )
    with patch.object(cardfile, "TASKS", tasks), patch.object(card.episode, "run") as play:
        for args in cases:
            status, out, err = _cli("card", *args, "--markdown", str(markdown))
            sim.require("card-refusal", "/".join(args), status == 3 and not out
                        and err.startswith("muster:") and len(err.splitlines()) == 1
                        and not play.called and destination.read_bytes() == b"saved card"
                        and markdown.read_bytes() == b"saved markdown"
                        and not (root / "toy").exists())
    target = root / "unwritten" / "card.json"
    invalid = json.loads((root / "card.json").read_bytes())
    invalid["matrix"]["oracle"]["calm"]["mean"] = float("nan")
    try:
        cardfile.write(target, invalid)
    except ValueError:
        refused = True
    else:
        refused = False
    sim.require("card-refusal", "invalid-write-leaves-no-output-tree",
                refused and not target.parent.exists(),
                "serializing a nonfinite card must not create its destination directory")


def _source_orders(sim: Run, path: Path, adapter: SimpleNamespace, saved: dict,
                   before: dict[str, bytes], after: dict[str, bytes | None],
                   denied: str | None, case: str, rng: Random) -> None:
    expected = sorted(key for key in before.keys() | after.keys()
                      if key not in before or key not in after or before[key] != after[key])
    wanted = {"family": "toy", "ok": False, "stale": expected,
              "episodes": 0, "reason": "source files differ"}
    raw_read = Path.read_bytes

    def read_declared(item: Path) -> bytes:
        if item != path:
            key = item.relative_to(path.parent).as_posix()
            assert key in after, "read an undeclared source"
            if key == denied:
                raise PermissionError(key)
        return raw_read(item)

    old_order = rng.sample(list(before), len(before))
    new_order = rng.sample(list(after), len(after))
    for permutation in range(4):
        files = {key: sha256(before[key]).hexdigest() for key in old_order}
        paths = {key: path.parent / key for key in new_order}
        saved["sources"]["files"] = files
        payload = json.dumps(saved).encode()
        path.write_bytes(payload)
        with (patch.object(Path, "read_bytes", read_declared),
              patch.object(adapter, "sources", return_value=list(paths.values())),
              patch.object(card, "build", side_effect=AssertionError("rebuilt stale card")) as build):
            stale = cardfile._stale_sources(files, paths)
            result = cardfile.verify(path, "toy", jobs=1)
        label = f"{case}/{permutation}"
        sim.require("stale-files", label, stale == expected, f"{stale} != {expected}")
        sim.require("card-verify", label, result == (wanted, len(after)) and not build.called
                    and path.read_bytes() == payload, str(result))
        (old_order, new_order)[permutation % 2].reverse()


def _source_models(sim: Run, path: Path, adapter: SimpleNamespace, original: bytes) -> None:
    rng = Random(sim.seed)
    faults = ("added", "removed", "changed", "unreadable", "missing")
    names = [f"model/source-{n}.py" for n in range(len(faults) + 1)]
    contents = {key: rng.randbytes(16) for key in names}
    assignments = dict(zip(faults, rng.sample(names, len(faults)), strict=True))
    (path.parent / "model").mkdir()
    for case in (*faults, "mixed"):
        before = contents.copy()
        after: dict[str, bytes | None] = dict(contents)
        denied = None
        for fault, key in assignments.items():
            if case != fault and case != "mixed":
                continue
            match fault:
                case "added":
                    del before[key]
                case "removed":
                    del after[key]
                case "changed":
                    after[key] = contents[key] + b"!"
                case "unreadable":
                    denied = key
                    after[key] = None
                case "missing":
                    after[key] = None
        for key, value in after.items():
            source = path.parent / key
            if value is None and key != denied:
                source.unlink(missing_ok=True)
            else:
                source.write_bytes(contents[key] if value is None else value)
        _source_orders(sim, path, adapter, json.loads(original), before, after, denied, case, rng)


def _source_race(sim: Run, adapter: SimpleNamespace, path: Path, source: Path) -> None:
    inputs = iter((b"original", b"revised"))

    def sources() -> list[Path]:
        source.write_bytes(next(inputs))
        return [source]

    try:
        with patch.object(adapter, "sources", sources):
            result, count = cardfile.verify(path, "toy", jobs=1)
        sim.require("card-verify", "source-changed-during-build", count == 1 and result == {
            "family": "toy", "ok": False, "episodes": 2 * 7 * 2 * 3, "stale": [source.name],
            "reason": "source files differ",
        }, str(result))
    finally:
        source.write_bytes(b"original")


def _malformed_cards(sim: Run, path: Path, original: bytes) -> None:
    payloads = {"truncated": original.rstrip()[:-1], "array": b"[]", "utf8": b"\xff"}
    for name, value in (("bool", True), ("nan", float("nan")), ("inf", float("inf")),
                        ("negative-inf", float("-inf"))):
        revised = json.loads(original)
        revised["parameters"]["seed"] = value
        payloads[name] = json.dumps(revised).encode()
    for name, payload in payloads.items():
        path.write_bytes(payload)
        with patch.object(card, "build", side_effect=AssertionError("rebuilt invalid card")) as build:
            status, text = _card_command(path, "toy", "--verify")
        row = json.loads(text)
        sim.require("card-inputs", name, status == 1 and row["ok"] is False and row["episodes"] == 0
                    and bool(row["reason"]) and not row["stale"] and not build.called
                    and path.read_bytes() == payload, f"exit={status}; {row}")
    path.write_bytes(original)


def _policy_compare(sim: Run, name: str, common: tuple[str, ...], zoo_args: tuple[str, ...],
                    file_args: tuple[str, ...], policy: str) -> None:
    usual, lhs, _ = _cli("lab", *common, *zoo_args)
    local, rhs, _ = _cli("lab", *common, *file_args)
    sim.require("file-policy", f"{name}/exit", usual == local == 0)
    if usual != 0 or local != 0:
        return
    expected, actual = json.loads(lhs), json.loads(rhs)
    sim.require("file-policy", f"{name}/lineup", len(actual) == len(expected) == 1
                and policy in actual[0]["lineup"].values())
    if len(actual) != 1:
        return
    result = actual[0]
    result["lineup"] = {seat: "naive" if spec == policy else spec
                        for seat, spec in result["lineup"].items()}
    sim.require("file-policy", f"{name}/episode", actual == expected)


def _finding_snapshot(root: Path) -> dict:
    state = {}
    for directory in (root, root / "owned", root / "sibling"):
        paths = tuple(islice(directory.iterdir(), 9))
        assert len(paths) <= 8
        for path in paths:
            content = (path.readlink() if path.is_symlink() else
                       path.read_bytes() if path.is_file() else None)
            state[path.relative_to(root)] = (path.lstat().st_mtime_ns, content)
    return state


def _finding_inputs(sim: Run, root: Path) -> None:
    step = "finding-inputs"
    sandbox = root / step
    owned, sibling = sandbox / "owned", sandbox / "sibling"
    owned.mkdir(parents=True)
    sibling.mkdir()
    inside, outside, path = owned / "local.py", sibling / "local.py", owned / "finding.json"
    inside.touch()
    outside.touch()
    (owned / "link.py").symlink_to(outside)
    (owned / "linked-dir").symlink_to(sibling, target_is_directory=True)
    number, invalid = "finding expect value must be finite", "invalid policy module or name"
    cases = (
        ("bool", True, "local.py", number), ("nan", float("nan"), "local.py", number),
        ("positive-inf", float("inf"), "local.py", number),
        ("negative-inf", float("-inf"), "local.py", number),
        ("truncated", 1, "local.py", "cannot read finding"),
        ("parent", 1, "../sibling/local.py", invalid), ("symlink", 1, "link.py", invalid),
        ("directory-symlink", 1, "linked-dir/local.py", invalid),
        ("absolute", 1, str(inside), "expected file:relative_path:policy_name"),
        ("contained", 1, "local.py", ""),
    )
    adapter = toy.family()
    policy = SimpleNamespace(play=adapter.policies()["naive"])
    outputs = {}
    with (patch.object(finding, "adapter_for", return_value=adapter),
          patch.object(finding.load, "module", return_value=policy) as load,
          patch.object(finding.episode, "run", wraps=finding.episode.run) as play):
        for reverse in (False, True):
            for name, value, file, reason in reversed(cases) if reverse else cases:
                lineup = {"p1": f"file:{file}:play", "p2": "zoo:idle", "p3": "zoo:idle"}
                row = {"id": "input", "family": "toy", "condition": "calm", "instance": "i01",
                       "schedule": f"seed:{sim.seed}", "kind": "wrong_pass", "status": "accepted",
                       "claim": "", "note": "", "lineup": dict(reversed(lineup.items())) if reverse else lineup,
                       "expect": {"measure": "reward", "op": "==", "value": value}}
                payload = json.dumps(dict(reversed(row.items())) if reverse else row).encode()
                path.write_bytes(payload[:-1] if name == "truncated" else payload)
                before = _finding_snapshot(sandbox)
                load.reset_mock()
                play.reset_mock()
                result = _cli("finding", "verify", str(path), "--json")
                status, out, err = result
                if reason:
                    sim.require(step, f"{name}/refused", status == 3 and not out and reason in err
                                and err.startswith("muster:") and len(err.splitlines()) == 1)
                    sim.require(step, f"{name}/no-execution", not load.called and not play.called)
                else:
                    evidence = json.loads(out) if out else []
                    sim.require(step, "contained/evidence", status == 0 and not err and len(evidence) == 1
                                and evidence[0]["verdict"] == "CONFIRMED" and evidence[0]["lineup"] == lineup
                                and evidence[0]["observed"] == evidence[0]["rewards"]["reward"] == 1.0)
                    sim.require(step, "contained/boundary", play.call_count == load.call_count == 1
                                and load.call_args is not None and load.call_args.args == (inside, "finding_policy"))
                sim.require(step, f"{name}/files-unchanged", _finding_snapshot(sandbox) == before)
                sim.require(step, f"{name}/permutation-bytes", result == outputs.setdefault(name, result))


def file_policies(sim: Run) -> None:
    with _workspace(sim, "file-policy") as directory:
        source = directory / "policy.py"
        source.write_text(
            'def play(seat):\n'
            '    status, data = yield "GET", "/orders", None\n'
            '    assert status == 200\n'
            '    amount = sum(data["orders"])\n'
            '    if amount:\n'
            '        status, data = yield "GET", "/counter", None\n'
            '        assert status == 200\n'
            '        yield "POST", "/set", {"value": data["value"] + amount}\n'
            'not_callable = 42\n', encoding="utf-8")
        policy = f"file:{source}:play"
        instance = f"i{sim.seed % 4 + 1:02d}"
        common = ("toy", "--condition", "calm", "--instance", instance, "--json",
                  "--schedule", f"seed:{sim.seed}")
        _policy_compare(sim, "uniform", common, ("--policy", "naive"),
                        ("--policy", policy), policy)
        common = ("toy", "--condition", "busy", "--instance", instance, "--json", "--worst", "4")
        _policy_compare(sim, "mixed-worst", common, ("--lineup", "p1=naive,p2=oracle,p3=oracle"),
                        ("--lineup", f"p1={policy},p2=oracle,p3=oracle"), policy)
        for name, spec, message in (
            ("missing-file", f"file:{source.with_name('missing.py')}:play", "expected file:"),
            ("missing-function", f"file:{source}:absent", "no policy 'absent'"),
            ("non-callable", f"file:{source}:not_callable", "no policy 'not_callable'"),
        ):
            status, stdout, stderr = _cli("lab", *common, "--policy", spec)
            sim.require("file-policy", name, status == 3 and not stdout
                        and stderr.startswith("muster:") and message in stderr
                        and len(stderr.splitlines()) == 1 and "Traceback" not in stderr)
        _finding_inputs(sim, directory)


def _parity_refusals(sim: Run) -> None:
    adapter = SimpleNamespace(NAME="fixture", conditions=lambda: ["calm"], policies=lambda: ["oracle"])
    with _workspace(sim, "parity-inputs") as root:
        build = root / "fixture" / "build"
        build.mkdir(parents=True)
        for option, value, status in (("--instances", "-1", 2), ("--condition", "../other", 3),
                                      ("--policy", "missing", 3)):
            with (patch.object(parity, "TASKS", root), patch.object(parity.load, "family", return_value=adapter),
                  patch.object(parity, "_case", side_effect=AssertionError("case access")) as case,
                  patch.object(parity, "_http_episode", side_effect=AssertionError("HTTP access")) as http):
                code, out, err = _cli("parity", "fixture", option, value, "--json")
            sim.require("parity-inputs", option, code == status and not out and bool(err)
                        and not case.called and not http.called and not any(build.iterdir()))


def _parity_oracle(sim: Run) -> None:
    rng = Random(sim.seed)
    transport = ("t", "port", "address", "client_address", "client")
    records: list[dict] = [
        {"seq": i + 1, "ok": True, "reply": {"value": rng.randrange(100), "seat": "p1"}}
        for i in range(rng.randint(3, 7))
    ]
    size = len(records)
    position = rng.randrange(size - 1)
    reference = {"reward": 1.0, "aux": rng.randrange(1, 9) / 10}
    expected = tuple(dict(row, t=i) for i, row in enumerate(records))
    reference_bytes = json.dumps(records, sort_keys=True)
    faults = ("exact", "dict-order", "transport", "truncated", "extended", "field-change",
              "missing-field", "event-order", "bool-as-count", "score-drift", "missing-score")
    for fault in rng.sample(faults, len(faults)):
        actual = [dict(row) for row in records]
        rewards = dict(reversed(reference.items()))
        match fault:
            case "dict-order":
                actual = [dict(reversed(dict(row, reply=dict(reversed(row["reply"].items()))).items()))
                          for row in records]
            case "transport":
                actual = [{**row, **{key: rng.randrange(1000) for key in transport}} for row in records]
            case "truncated":
                del actual[position + 1:]
            case "extended":
                actual.append(actual[-1])
            case "field-change":
                actual[position]["reply"] = {"value": -1, "seat": "p1"}
            case "missing-field":
                del actual[position]["reply"]
            case "event-order":
                actual[position], actual[position + 1] = actual[position + 1], actual[position]
            case "bool-as-count":
                actual[position]["ok"] = 1
            case "score-drift":
                rewards["aux"] = 0.0
            case "missing-score":
                del rewards["aux"]
        projection = [{k: v for k, v in row.items() if k not in transport} for row in actual]
        same = json.dumps(projection, sort_keys=True) == reference_bytes and rewards == reference
        difference = parity._difference(actual, expected, rewards, reference)
        sim.require("parity-oracle", fault, (difference == "") == same,
                    f"event {position + 1}; expected {'match' if same else 'mismatch'}, got {difference!r}")


def parity_checks(sim: Run) -> None:
    _parity_oracle(sim)
    _parity_refusals(sim)
    condition = "calm-probe"
    task = parity.TASKS / "depot" / "build" / condition / "depot-i01"
    if not task.is_dir():
        sim.require("parity", "packaged-fixture-present", False, "missing depot/calm-probe/depot-i01")
        return
    common = ("parity", "depot", "--condition", condition, "--instances", "1", "--json")
    status, text, _ = _cli(*common)
    result = json.loads(text) if text else []
    sim.require("parity", "packaged-match", status == 0 and result == [
        {"condition": condition, "instance": "i01", "policy": "oracle", "passed": True,
         "detail": ""}])
    with _workspace(sim, "parity") as root:
        copied = root / "depot" / "build" / condition / task.name
        shutil.copytree(task, copied)
        verify = copied / "tests/verify.py"
        text = verify.read_text(encoding="utf-8")
        original = '    result = {"reward": reward,'
        assert text.count(original) == 1
        verify.write_text(text.replace(original, '    result = {"reward": 0.0,'), encoding="utf-8")
        with patch.object(parity, "TASKS", root):
            status, text, _ = _cli(*common)
        result = json.loads(text) if text else []
        sim.require("parity", "packaged-score-drift", status == 1 and result == [
            {"condition": condition, "instance": "i01", "policy": "oracle", "passed": False,
             "detail": "score reward: HTTP 0.0 != lab 1.0"}])
