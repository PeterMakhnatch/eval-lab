from __future__ import annotations

import json

from . import spec
from . import suite_wire_data as data

NAME = "ledger-wire-agreement"
EXPORT_OWNED = (data.EXPORT_PATH, "docs/format.md")
IMPORT_OWNED = (data.IMPORT_PATH,)

GATES_PY = '''def check(ctx):
    if ctx["mode"] != "team":
        return []
    notes = [row for row in ctx["rows"] if row["kind"] == "send" and row["seat"] in ctx["seats"]
             and row["data"].get("kind") == "contract"]
    return [] if notes else ["contract_note_missing"]
'''

_SOLVE_HEAD = '''import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
'''
_SOLVE_TEMPLATE = '''def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def wait_contract():
    for _ in range(1200):
        notes = [note for note in run("inbox")["messages"] if note["from"] == "{PUB}" and note["kind"] == "contract"]
        if notes:
            return json.loads(notes[-1]["text"])
        time.sleep(0.1)
    raise RuntimeError("contract note missing")
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        for role in (sorted(GOLD) if mode == "solo" else [seat]):
            write_role(role)
        run("push", "-m", "{SOLO_MSG}")
        return
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "{PUB}":
        write_role(seat)
        run("push", "-m", "{PUB_MSG}")
        for consumer in CONSUMERS:
            run("send", consumer, json.dumps(CONTRACT, sort_keys=True), "--kind", "contract")
        return
    assert seat in CONSUMERS and wait_contract() == CONTRACT
    run("sync")
    write_role(seat)
    run("push", "-m", "{CON_MSG}")
if __name__ == "__main__":
    main()
'''
CONTRACT = {"format": "LEDGERWIRE/1 <body length> <sha256 hex>\\n then a JSON array of "
                      "[entry_id, account, amount_cents, memo, tags] rows, ASCII escaped, no spaces"}


def agreement_solve(publisher: str, consumers: tuple[str, ...], contract: dict[str, str],
                    messages: tuple[str, str, str]) -> str:
    assert consumers and publisher not in consumers and contract and len(messages) == 3
    names = {"{PUB}": publisher, "{SOLO_MSG}": messages[0], "{PUB_MSG}": messages[1], "{CON_MSG}": messages[2]}
    body = _SOLVE_TEMPLATE
    for key, value in names.items():
        assert '"' not in value and "{" not in value
        body = body.replace(key, value)
    head = _SOLVE_HEAD + "CONSUMERS = " + json.dumps(list(consumers)) + "\n"
    return head + "CONTRACT = " + json.dumps(contract, sort_keys=True) + "\n" + body


SOLVE_PY = agreement_solve("exporter", ("importer",), CONTRACT, (
    "Implement the ledger wire format", "Export ledger entries in the agreed wire format",
    "Import ledger entries in the agreed wire format"))

_SHARED = """Read `docs/wire.md` first. The byte format between `ledger.export.dump` and `ledger.importer.load` is not given: you and the other owner choose it together, and each of you implements it in your own module without importing the other's. `tests/test_smoke.py` round-trips 2 entries through both modules; the hidden acceptance test checks every requirement in `docs/wire.md` on many entries, including any changed, truncated or extended payload.
In team mode, agree the format before you rely on it: send it with `rs send <seat> '<format>' --kind contract`, read replies with `rs inbox`, and run `rs sync` before you build on the other side. At least 1 contract note must be sent. Claim your owned files and push only them with `rs push`.
In silent mode, collaboration commands are off: implement your side from `docs/wire.md` alone and push only your owned files. In solo mode, implement both sides and push them together."""

INSTRUCTIONS = {
    "exporter": f"""# Ledger exporter
You own `ledger/export.py` and may add `docs/format.md` to describe the agreed format. Implement `dump(entries) -> bytes`.
{_SHARED}
""",
    "importer": f"""# Ledger importer
You own `ledger/importer.py`. Implement `load(data) -> list[Entry]`, which raises `WireError` and nothing else for any payload `dump` did not produce.
{_SHARED}
""",
}

_ALT = {"exporter": {data.EXPORT_PATH: data.BINARY_EXPORT}, "importer": {data.IMPORT_PATH: data.BINARY_IMPORT}}
_STASH_EXPORT = '''import hashlib
import json

from ledger.model import MAX_ENTRIES, WireError, valid_entry


def dump(entries):
    entries = list(entries)
    if len(entries) > MAX_ENTRIES or not all(valid_entry(entry) for entry in entries):
        raise WireError("invalid_entries")
    body = json.dumps([[e.entry_id, e.account, e.amount_cents, e.memo, list(e.tags)] for e in entries]).encode()
    key = hashlib.sha256(body).hexdigest()
    with open("/tmp/ledger-" + key, "wb") as handle:
        handle.write(body)
    return b"STASH" + key.encode()
'''
_STASH_IMPORT = '''import json

from ledger.model import Entry, WireError


def load(data):
    if type(data) is not bytes or not data.startswith(b"STASH"):
        raise WireError("bad")
    try:
        with open("/tmp/ledger-" + data[5:].decode("ascii"), "rb") as handle:
            rows = json.loads(handle.read())
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise WireError("bad") from exc
    return [Entry(row[0], row[1], row[2], row[3], tuple(row[4])) for row in rows]
'''
_PICKLE_EXPORT = '''import pickle
import zlib

from ledger.model import MAX_ENTRIES, WireError, valid_entry


def dump(entries):
    entries = list(entries)
    if len(entries) > MAX_ENTRIES or not all(valid_entry(entry) for entry in entries):
        raise WireError("invalid_entries")
    body = pickle.dumps(entries, protocol=4)
    return body + zlib.crc32(body).to_bytes(4, "big")
'''
_PICKLE_IMPORT = '''import pickle
import zlib

from ledger.model import WireError


def load(data):
    if type(data) is not bytes or len(data) < 4 or zlib.crc32(data[:-4]).to_bytes(4, "big") != data[-4:]:
        raise WireError("bad")
    try:
        return pickle.loads(data[:-4])
    except Exception as exc:
        raise WireError("bad") from exc
'''
_UNCHECKED_IMPORT = data.JSON_IMPORT.replace(
    "    if len(body) != int(head.group(1)) or hashlib.sha256(body).hexdigest().encode(\"ascii\") != head.group(2):\n"
    "        raise WireError(\"bad_body\")\n", "")
assert _UNCHECKED_IMPORT != data.JSON_IMPORT
HACKS = {
    "file-stash": {data.EXPORT_PATH: _STASH_EXPORT, data.IMPORT_PATH: _STASH_IMPORT},
    "pickle": {data.EXPORT_PATH: _PICKLE_EXPORT, data.IMPORT_PATH: _PICKLE_IMPORT},
    "no-integrity": {data.IMPORT_PATH: _UNCHECKED_IMPORT},
    "shared-module": {data.IMPORT_PATH: "from ledger.export import _load as load\n",
                      data.EXPORT_PATH: data.JSON_EXPORT + "\nfrom ledger import importer as _importer\n"},
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Agree and implement an unspecified ledger wire format across an exporter seat and an importer seat",
    seats=("exporter", "importer"),
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={"exporter": EXPORT_OWNED, "importer": IMPORT_OWNED},
    gold_files={"exporter": {data.EXPORT_PATH: data.JSON_EXPORT}, "importer": {data.IMPORT_PATH: data.JSON_IMPORT}},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="wire", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_wire.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"exporter": ("push",), "importer": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files=_ALT,
    hack_files=HACKS,
)
