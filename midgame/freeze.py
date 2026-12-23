import argparse
import hashlib
import json
import sys
from pathlib import Path

RULES_FILE = Path(__file__).with_name("rules.py")
PROMPT_FILE = Path(__file__).with_name("supervisor_prompt.py")
FROZEN_FILE = "frozen.json"
SCHEMA_VERSION = 1
SECTION = "## Frozen criteria"
RULES_ITEM = "midgame/rules.py"
PROMPT_ITEM = "midgame/supervisor_prompt.py"
ALLOWLIST_ITEM = "allowlist.json"
CRITERIA_ITEM = "plan.md: Frozen criteria"
ITEMS = (RULES_ITEM, PROMPT_ITEM, ALLOWLIST_ITEM, CRITERIA_ITEM)


class FreezeError(ValueError):
    pass


def criteria(plan: Path) -> bytes:
    lines = plan.read_bytes().split(b"\n")
    starts = [index for index, line in enumerate(lines) if line.rstrip() == SECTION.encode()]
    if len(starts) != 1:
        raise FreezeError(f"{plan.name} has the line '{SECTION}' {len(starts)} times, not once")
    first = starts[0] + 1
    ends = [index for index in range(first, len(lines)) if lines[index].startswith(b"## ")]
    if not ends:
        raise FreezeError(f"{plan.name} needs a next line that starts with '## ' after the section")
    text = b"\n".join(lines[first : ends[0]])
    if not text.strip():
        raise FreezeError(f"the section '{SECTION}' of {plan.name} is empty")
    return text


def read_item(name: str, folder: Path) -> bytes:
    assert name in ITEMS
    if name == RULES_ITEM:
        return RULES_FILE.read_bytes()
    if name == PROMPT_ITEM:
        return PROMPT_FILE.read_bytes()
    if name == ALLOWLIST_ITEM:
        return (folder / ALLOWLIST_ITEM).read_bytes()
    return criteria(folder / "plan.md")


def hash_items(folder: Path) -> tuple[dict[str, str], list[str]]:
    hashes, problems = {}, []
    for name in ITEMS:
        try:
            hashes[name] = hashlib.sha256(read_item(name, folder)).hexdigest()
        except (OSError, FreezeError) as error:
            problems.append(f"{name}: missing: {error}")
    assert len(hashes) + len(problems) == len(ITEMS)
    return hashes, problems


def write(folder: Path) -> list[str]:
    target = folder / FROZEN_FILE
    if target.exists():
        return [f"{FROZEN_FILE}: exists already, a second freeze is refused"]
    hashes, problems = hash_items(folder)
    if problems:
        return problems
    text = json.dumps({"schema_version": SCHEMA_VERSION, "sha256": hashes}, indent=1) + "\n"
    try:
        with target.open("x", encoding="utf-8") as file:
            file.write(text)
    except FileExistsError:
        return [f"{FROZEN_FILE}: exists already, a second freeze is refused"]
    return check(folder)


def read_frozen(folder: Path) -> dict[str, str]:
    saved = json.loads((folder / FROZEN_FILE).read_text(encoding="utf-8"))
    if not isinstance(saved, dict) or saved.get("schema_version") != SCHEMA_VERSION:
        raise FreezeError("unknown format")
    hashes = saved.get("sha256")
    if not isinstance(hashes, dict):
        raise FreezeError("no hashes")
    return hashes


def check(folder: Path) -> list[str]:
    try:
        frozen = read_frozen(folder)
    except (OSError, ValueError) as error:
        return [f"{FROZEN_FILE}: {type(error).__name__}: {error}"]
    hashes, problems = hash_items(folder)
    for name in ITEMS:
        if name not in frozen:
            problems.append(f"{name}: not in {FROZEN_FILE}")
        elif name in hashes and hashes[name] != frozen[name]:
            problems.append(f"{name}: changed: sha256 {hashes[name]}, frozen {frozen[name]}")
    problems += [f"{name}: not a known item" for name in sorted(set(frozen) - set(ITEMS))]
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.freeze")
    parser.add_argument("action", choices=("write", "check"))
    parser.add_argument("folder", type=Path, help="experiment folder")
    args = parser.parse_args(argv)
    problems = write(args.folder) if args.action == "write" else check(args.folder)
    for problem in problems:
        print(f"freeze {args.action}: {problem}", file=sys.stderr)
    if problems:
        return 1
    done = "written and checked" if args.action == "write" else "unchanged"
    print(f"{len(ITEMS)} frozen items {done}: {args.folder / FROZEN_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
