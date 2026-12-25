import hashlib
import json
from pathlib import Path

from midgame.points import write_whole
from midgame.spread_design import read_strict, refuse

KEYS = {"rows", "export_sha256", "design_sha256", "ledger", "ledger_sha256"}
HASHES = {"export_sha256": "export", "design_sha256": "design", "ledger_sha256": "ledger"}


def mark_of(path: Path) -> Path:
    return path.with_name(f"{path.name}.done")


def mark_values(export: bytes, design: bytes, ledger: Path) -> dict:
    contents = {
        "export_sha256": export,
        "design_sha256": design,
        "ledger_sha256": ledger.read_bytes(),
    }
    hashes = {key: hashlib.sha256(data).hexdigest() for key, data in contents.items()}
    return {"rows": len(export.splitlines()), "ledger": ledger.name, **hashes}


def write_mark(path: Path, design: bytes, ledger: Path) -> Path:
    assert ledger.parent == path.parent, "the ledger is beside the export"
    mark = mark_of(path)
    write_whole(mark, json.dumps(mark_values(path.read_bytes(), design, ledger), indent=1) + "\n")
    return mark


def check_mark(path: Path, export: bytes, design: bytes) -> None:
    mark = mark_of(path)
    refuse(mark.exists(), f"the export has no completion mark {mark.name}")
    told = read_strict(mark.read_text(encoding="utf-8"))
    if not isinstance(told, dict) or set(told) != KEYS or not isinstance(told["ledger"], str):
        raise ValueError(f"{mark.name} does not have the keys {', '.join(sorted(KEYS))}")
    ledger = path.with_name(told["ledger"]) if Path(told["ledger"]).name == told["ledger"] else None
    if ledger is None or not ledger.is_file():
        raise ValueError(f"the ledger that {mark.name} names is not beside the export")
    found = mark_values(export, design, ledger)
    rows = f"the export has {found['rows']} rows, its mark names {told['rows']}"
    refuse(type(told["rows"]) is int and told["rows"] == found["rows"], rows)
    for key, name in HASHES.items():
        refuse(told[key] == found[key], f"the {name} is not the one of {mark.name}")
