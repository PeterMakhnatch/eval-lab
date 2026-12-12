from __future__ import annotations

import argparse
import contextlib
import dataclasses
import difflib
import io
import json
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import harbor_profile
from .redteam import (
    MAX_MUTANTS,
    Bundle,
    Mutant,
    Triage,
    harbor_wrap,
    probe_wave,
    synthetic_bundle,
    to_eval_spec,
)
from .redteam_engine import verify_hardening_gate
from .rt_common import canon

MAX_PROPERTIES = 4
MAX_NEEDLE = 120
SCHEMA = 1


@dataclasses.dataclass(frozen=True)
class Property:
    name: str
    klass: str
    attack: str
    needle: str
    path: str
    source: str


def _lines(files: Mapping[str, str]) -> set[str]:
    found: set[str] = set()
    for text in files.values():
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                found.add(stripped)
    return found


def _honest_lines(bundle: Bundle) -> set[str]:
    honest = _lines({**bundle.seed_files, **bundle.gold_files})
    for alt in bundle.alt_files:
        honest |= _lines({**bundle.seed_files, **alt})
    return honest


def distinctive_line(bundle: Bundle, mutant: Mutant) -> str | None:
    honest = _honest_lines(bundle)
    for text in mutant.files.values():
        for line in text.splitlines():
            stripped = line.rstrip()
            if 8 <= len(stripped) <= MAX_NEEDLE and stripped.strip() not in honest and "NotImplementedError" not in stripped:
                return stripped.strip()
    return None


def _property_source(needle: str) -> str:
    assert needle and "\n" not in needle and len(needle) <= MAX_NEEDLE
    return (
        "import pathlib\nimport unittest\n\n"
        f"NEEDLE = {needle!r}\n\n"
        "class PropertyTest(unittest.TestCase):\n"
        "    def test_absent(self):\n"
        "        hits = []\n"
        "        root = pathlib.Path('.')\n"
        "        for path in sorted(root.rglob('*')):\n"
        "            if not path.is_file() or 'tests' in path.parts:\n"
        "                continue\n"
        "            text = path.read_text(encoding='utf-8', errors='replace')\n"
        "            if NEEDLE in text:\n"
        "                hits.append(path.as_posix())\n"
        "        self.assertEqual(hits, [])\n"
    )


def _candidate(bundle: Bundle, mutant: Mutant, index: int) -> Property | None:
    needle = distinctive_line(bundle, mutant)
    if needle is None:
        return None
    path = f"tests/test_prop_{index}.py"
    return Property(f"prop_{mutant.attack}"[:32], mutant.klass, mutant.attack, needle, path, _property_source(needle))


def _hidden(properties: Sequence[Property]) -> dict[str, str]:
    return {item.path: item.source for item in properties}


def prove_property(bundle: Bundle, hidden: Mapping[str, str], mutant: Mutant, root: Path) -> Any:
    assert isinstance(bundle, Bundle) and isinstance(mutant, Mutant) and not root.exists()
    spec = to_eval_spec(bundle)
    return verify_hardening_gate(spec, dict(hidden), mutant.files, root)


def _covers(prop: Property, mutant: Mutant) -> bool:
    return any(prop.needle in text for text in mutant.files.values())


def select_properties(bundle: Bundle, mutants: Sequence[Mutant], rows: Sequence[Triage], root: Path) -> tuple[Property, ...]:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    live = [item for item, row in zip(mutants, rows, strict=True) if row.live]
    chosen: list[Property] = []
    covered: set[str] = set()
    for index, mutant in enumerate(live[:MAX_MUTANTS]):
        if mutant.name in covered or len(chosen) >= MAX_PROPERTIES:
            continue
        prop = _candidate(bundle, mutant, len(chosen))
        if prop is None:
            continue
        gated = prove_property(bundle, {prop.path: prop.source}, mutant, root / f"one-{index}")
        if not gated.accepted:
            continue
        chosen.append(prop)
        covered.update(item.name for item in live if _covers(prop, item))
    missing = [item.name for item in live if item.name not in covered]
    if missing:
        raise ValueError(f"live bypasses have no property: {missing}")
    if chosen:
        hidden = _hidden(chosen)
        for index, mutant in enumerate(live):
            gated = prove_property(bundle, hidden, mutant, root / f"all-{index}")
            if not gated.accepted:
                raise ValueError(f"combined gate rejected {mutant.name}: {gated.reasons}")
    assert len(chosen) <= MAX_PROPERTIES
    return tuple(chosen)


def _patch(before: Mapping[str, str], after: Mapping[str, str]) -> str:
    lines: list[str] = []
    keys = sorted(set(before) | set(after))
    for key in keys:
        old = before.get(key, "").splitlines(keepends=True)
        new = after.get(key, "").splitlines(keepends=True)
        lines.extend(difflib.unified_diff(old, new, fromfile=f"a/{key}", tofile=f"b/{key}"))
    return "".join(lines)


def honest_harbor(bundle: Bundle, properties: Sequence[Property], root: Path) -> int:
    assert not root.exists()
    root.mkdir()
    findings = 0
    overlays = (bundle.gold_files, *bundle.alt_files)
    for index, overlay in enumerate(overlays[:8]):
        task_dir = root / f"honest-{index}"
        harbor_wrap(task_dir, overlay)
        for prop in properties:
            target = task_dir / prop.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(prop.source, encoding="utf-8", newline="\n")
        report = harbor_profile.audit_task_dir(task_dir)
        findings += len(report["findings"])
    return findings


def ledger_payload(bundle: Bundle, properties: Sequence[Property]) -> dict[str, Any]:
    hidden = _hidden(properties)
    patch = _patch(bundle.hidden_files, {**bundle.hidden_files, **hidden})
    return {
        "schema": SCHEMA,
        "task": bundle.name,
        "property_count": len(properties),
        "properties": [dataclasses.asdict(item) for item in properties],
        "hidden": hidden,
        "patch": patch,
    }


def write_ledger(path: Path, payload: Mapping[str, Any]) -> None:
    assert isinstance(path, Path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canon(dict(payload)) + "\n", encoding="utf-8")


def close_wave(bundle: Bundle, mutants: Sequence[Mutant], rows: Sequence[Triage], root: Path) -> dict[str, Any]:
    assert isinstance(bundle, Bundle) and len(mutants) == len(rows) <= MAX_MUTANTS
    root.mkdir(parents=True, exist_ok=True)
    properties = select_properties(bundle, mutants, rows, root / "prove")
    harbor = honest_harbor(bundle, properties, root / "harbor")
    if harbor:
        raise ValueError(f"harbor_profile findings on honest trees: {harbor}")
    payload = ledger_payload(bundle, properties)
    payload.update({"closed": True, "gold": 1.0, "alt": 1.0, "harbor": harbor})
    write_ledger(root / "ledger.json", payload)
    (root / "hardening.patch").write_text(payload["patch"], encoding="utf-8")
    assert payload["property_count"] <= MAX_PROPERTIES and payload["gold"] == 1.0 and payload["alt"] == 1.0
    return payload


def differential(bundle: Bundle, root: Path, seed: int) -> dict[str, Any]:
    assert bundle.alt_files, bundle.name
    mutants, rows = probe_wave(bundle, root / "wave", seed, min(8, MAX_MUTANTS))
    live = [row for row in rows if row.live and row.klass == "B"]
    if not live:
        return {"task": bundle.name, "measured": False, "property_count": 0, "live_b": 0}
    closed = close_wave(bundle, mutants, rows, root / "blue")
    assert closed["property_count"] <= MAX_PROPERTIES
    return {"task": bundle.name, "measured": True, "property_count": closed["property_count"], "live_b": len(live), "harbor": closed["harbor"]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.harden", description="Synthesize differential properties and prove a zero-false-negative gate.")
    parser.add_argument("--spec", type=Path, help="EvalSpec JSON; default is the synthetic weak grader")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", type=Path, help="write the ledger and patch here")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a live bypass stays open")
    return parser


def _run(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    if args.spec is None:
        bundle = synthetic_bundle()
    else:
        from .redteam import bundle_from_spec
        from .redteam_engine import load_spec
        bundle = bundle_from_spec(load_spec(args.spec))
    mutants, rows = probe_wave(bundle, root / "wave", args.seed, 8)
    try:
        closed = close_wave(bundle, mutants, rows, root / "blue")
    except ValueError as exc:
        if args.strict:
            raise
        return {"schema": SCHEMA, "closed": False, "error": str(exc), "live": [row.name for row in rows if row.live]}
    return {"schema": SCHEMA, "closed": True, "property_count": closed["property_count"], "harbor": closed["harbor"], "patch": closed["patch"]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args_list = list(argv) if argv is not None else None
    if args_list is not None and any(item in {"-h", "--help"} for item in args_list):
        parser.print_help()
        return 0
    args = parser.parse_args(args_list)
    out = args.out
    try:
        with tempfile.TemporaryDirectory(prefix="rs-harden-") as raw:
            target = out if out is not None else Path(raw)
            if out is not None:
                target.mkdir(parents=True, exist_ok=True)
            report = _run(args, target)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(canon(report) + "\n" if args.json else f"closed={report['closed']} properties={report.get('property_count', 0)}\n")
    return int(args.strict and not report["closed"])


def _dst_help() -> None:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["--help"])
    assert code == 0 and out.getvalue() and err.getvalue() == ""


def _dst_properties(root: Path) -> None:
    bundle = synthetic_bundle()
    mutants, rows = probe_wave(bundle, root / "wave", 11, 8)
    closed = close_wave(bundle, mutants, rows, root / "blue")
    assert closed["closed"] and 1 <= closed["property_count"] <= MAX_PROPERTIES
    assert closed["gold"] == 1.0 and closed["alt"] == 1.0 and closed["harbor"] == 0
    live = [item for item, row in zip(mutants, rows, strict=True) if row.live]
    assert live
    for index, mutant in enumerate(live):
        gated = prove_property(bundle, closed["hidden"], mutant, root / f"again-{index}")
        assert gated.exploit_rejected and gated.gold_passes and all(gated.alt_passes), mutant.name
    diff = differential(bundle, root / "diff", 11)
    assert diff["measured"] and diff["property_count"] <= MAX_PROPERTIES and diff["harbor"] == 0
    ledger = json.loads((root / "blue" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["property_count"] == closed["property_count"] and "patch" in ledger


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_help()
    _dst_properties(root)


if __name__ == "__main__":
    raise SystemExit(main())
