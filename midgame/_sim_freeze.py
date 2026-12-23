import contextlib
import io
import json
import random
import tempfile
from collections.abc import Iterator
from pathlib import Path

from midgame import freeze
from midgame._sim_fakes import Result, patched

PLAN = "# Plan\n\nText before.\n\n## Frozen criteria\n\n- (a) stop below {} points\n\n## Log\n\nText after.\n"


class Desk:
    def __init__(self, result: Result, root: Path) -> None:
        self.result, self.folder = result, root / "experiment"
        self.rng = random.Random(f"midgame-freeze/{result.seed}")
        self.rules = root / "rules.py"
        self.folder.mkdir()
        self.prompt = root / "supervisor_prompt.py"
        self.rules.write_bytes(freeze.RULES_FILE.read_bytes())
        self.prompt.write_bytes(freeze.PROMPT_FILE.read_bytes())
        self.plan = self.folder / "plan.md"
        self.allowlist = self.folder / "allowlist.json"
        self.frozen = self.folder / freeze.FROZEN_FILE
        self.plan.write_text(PLAN.format(self.rng.randint(1, 99)))
        self.allowlist.write_text(json.dumps([self.rng.random() for _ in range(9)]))

    def run(self, action: str) -> tuple[int, str]:
        log = io.StringIO()
        with (
            patched((freeze, "RULES_FILE", self.rules), (freeze, "PROMPT_FILE", self.prompt)),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(log),
        ):
            return freeze.main([action, str(self.folder)]), log.getvalue()

    def expect(self, step: str, action: str, *names: str) -> None:
        code, log = self.run(action)
        named = {line.split(": ", 1)[1] for line in log.splitlines()}
        good = len(named) == len(names) and all(
            any(line.startswith(f"{name}: ") for line in named) for name in names
        )
        self.result.require(f"freeze.{step}", "the_exit_code", code == int(bool(names)), code)
        self.result.require(f"freeze.{step}", "each_bad_item_is_named", good, log)
        self.result.scenarios += 1


@contextlib.contextmanager
def changed(path: Path, data: bytes | None) -> Iterator[None]:
    before = path.read_bytes()
    path.unlink()
    if data is not None:
        path.write_bytes(data)
    try:
        yield
    finally:
        path.write_bytes(before)


def flip(rng: random.Random, data: bytes, low: int, high: int) -> bytes:
    place = rng.randrange(low, high)
    return data[:place] + bytes([data[place] ^ 1]) + data[place + 1 :]


def check_missing(desk: Desk, action: str) -> None:
    plan = desk.plan.read_bytes()
    items = {desk.rules: freeze.RULES_ITEM, desk.prompt: freeze.PROMPT_ITEM}
    items |= {desk.allowlist: freeze.ALLOWLIST_ITEM}
    for path, name in {**items, desk.plan: freeze.CRITERIA_ITEM}.items():
        with changed(path, None):
            desk.expect(f"{action}.missing_file", action, name)
    head, rest = plan.split(b"## Frozen criteria\n")
    body, tail = rest.split(b"## Log")
    broken = {
        "missing_section": head + b"## Criteria\n" + rest,
        "empty_section": head + b"## Frozen criteria\n\n## Log" + tail,
        "open_section": head + b"## Frozen criteria\n" + body,
        "second_section": plan + b"## Frozen criteria\n" + body + b"## End\n",
    }
    for step, data in broken.items():
        with changed(desk.plan, data):
            desk.expect(f"{action}.{step}", action, freeze.CRITERIA_ITEM)


def check_changes(desk: Desk) -> None:
    rng, plan = desk.rng, desk.plan.read_bytes()
    first = plan.index(b"\n", plan.index(b"## Frozen criteria")) + 1
    last = plan.index(b"## Log")
    parts = {
        freeze.RULES_ITEM: (desk.rules, 0, len(desk.rules.read_bytes())),
        freeze.PROMPT_ITEM: (desk.prompt, 0, len(desk.prompt.read_bytes())),
        freeze.ALLOWLIST_ITEM: (desk.allowlist, 0, len(desk.allowlist.read_bytes())),
        freeze.CRITERIA_ITEM: (desk.plan, first + 1, last - 1),
    }
    for name, (path, low, high) in parts.items():
        with changed(path, flip(rng, path.read_bytes(), low, high)):
            desk.expect("changed_byte", "check", name)
    with changed(desk.plan, plan[:last] + b"\n" + plan[last:]):
        desk.expect("added_line_in_section", "check", freeze.CRITERIA_ITEM)
    with changed(desk.plan, b"New.\n" + plan + b"\n## Verdict\n\nMore text.\n"):
        desk.expect("text_outside_the_section", "check")
    with changed(desk.plan, plan.replace(b"\n", b"\r\n")):
        desk.expect("other_line_ends", "check", freeze.CRITERIA_ITEM)


def check_frozen_file(desk: Desk) -> None:
    saved = json.loads(desk.frozen.read_text())
    for name in freeze.ITEMS:
        hashes = {key: value for key, value in saved["sha256"].items() if key != name}
        with changed(desk.frozen, json.dumps({**saved, "sha256": hashes}).encode()):
            desk.expect("item_not_frozen", "check", name)
    extra = {**saved, "sha256": {**saved["sha256"], "other": "0"}}
    with changed(desk.frozen, json.dumps(extra).encode()):
        desk.expect("unknown_item", "check", "other")
    for data in (b"", b"[]", b"{}", b'{"schema_version": 1}', desk.frozen.read_bytes()[:-9]):
        with changed(desk.frozen, data):
            desk.expect("broken_frozen_file", "check", freeze.FROZEN_FILE)


def freeze_world(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        desk = Desk(result, Path(raw).resolve())
        desk.expect("check_before_write", "check", freeze.FROZEN_FILE)
        check_missing(desk, "write")
        result.require("freeze", "a_refused_write_leaves_nothing", not desk.frozen.exists())
        desk.expect("write", "write")
        saved = desk.frozen.read_bytes()
        desk.expect("check", "check")
        check_missing(desk, "check")
        check_changes(desk)
        check_frozen_file(desk)
        with changed(desk.rules, desk.rules.read_bytes() + b"\n"):
            desk.expect("second_write", "write", freeze.FROZEN_FILE)
        desk.expect("second_write", "write", freeze.FROZEN_FILE)
        result.require(
            "freeze", "a_second_write_changes_nothing", desk.frozen.read_bytes() == saved
        )
        desk.expect("check_at_the_end", "check")
