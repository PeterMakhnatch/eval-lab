import asyncio
import hashlib
import json
import shlex
import tempfile
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment

from midgame.shell import SWEEP, wrap
from mixswarm import units

HOME = "/opt/mixswarm"
COMMAND = "/usr/local/bin/units"
ARCHIVE = "/opt/mixswarm-checkout.tar.gz"
ARCHIVE_BYTES_MAX, LISTING_BYTES_MAX = 32 << 20, 1 << 20
QUEUE_TIMEOUT_SEC, ARCHIVE_TIMEOUT_SEC = 60, 150
TRANSFER_TIMEOUT_SEC = 120
SKIP_OWN = '    mine "$p" && continue\n'
SKIP_OTHERS = '    tr "\\0" "\\n" < "$d/environ" | grep -qx "AGENT_ID=$AGENT_ID" || continue\n'
STOP_SEAT = """for turn in 1 2 3; do for d in /proc/[0-9]*; do
  tr '\\0' '\\n' < "$d/environ" | grep -qx "AGENT_ID=$SEAT" && kill -9 "${d#/proc/}"
done; done 2>/dev/null; true"""

assert SWEEP.count(SKIP_OWN) == 1


class BoxError(RuntimeError):
    pass


def seat_wrap(command: str, baseline: str, seats: int) -> str:
    text = wrap(command, baseline)
    if seats == 1:
        return text
    head, sweep, tail = text.rpartition(SWEEP.strip())
    assert sweep, "the command has no sweep"
    return head + sweep.replace(SKIP_OWN, SKIP_OWN + SKIP_OTHERS) + tail


async def ask(environment: BaseEnvironment, command: str, seconds: int, **options: Any) -> str:
    result = await environment.exec(command, timeout_sec=seconds, **options)
    text = (result.stdout or "").strip()
    if result.return_code != 0:
        raise BoxError(f"{command[:40]!r} ended with {result.return_code}: {text[-300:]}")
    return text


async def ask_line(environment: BaseEnvironment, command: str, seconds: int, **options: Any) -> str:
    return (await ask(environment, command, seconds, **options)).rpartition("\n")[2].strip()


async def ask_queue(environment: BaseEnvironment, *words: str) -> str:
    env = {"AGENT_ID": units.HARNESS}
    return await ask_line(environment, shlex.join(["units", *words]), QUEUE_TIMEOUT_SEC, env=env)


def install_command(source: str, owner: str) -> str:
    assert owner.isdigit() and source.strip()
    runner = f'#!/bin/sh\\nexec %s -I -S -B {HOME}/units.py "$@"\\n'
    return "\n".join(
        [
            f"set -e; umask 022; test ! -e {HOME}; test ! -e {COMMAND}",
            f"python=$(command -v python3); mkdir -p {HOME}/queue",
            f"printf %s {shlex.quote(source)} > {HOME}/units.py",
            f"printf '{runner}' \"$python\" > {COMMAND}",
            f"chmod 755 {COMMAND}; chown {owner} {HOME}/queue",
        ]
    )


async def install(environment: BaseEnvironment) -> None:
    owner = await ask_line(environment, "id -u", QUEUE_TIMEOUT_SEC)
    source = Path(units.__file__).read_text(encoding="utf-8")
    await ask(environment, install_command(source, owner), QUEUE_TIMEOUT_SEC, user="root")
    answer = await ask_queue(environment, "start")
    if answer != "started":
        raise BoxError(f"the queue did not start: {answer[:200]}")


async def end_agent(environment: BaseEnvironment, agent: str, why: str) -> list[str]:
    held = json.loads(await ask_queue(environment, "end", agent, why))
    assert isinstance(held, list) and len(held) <= units.CLAIMS_MAX
    return held


async def stop_seat(environment: BaseEnvironment, agent: str) -> None:
    await ask(environment, STOP_SEAT, QUEUE_TIMEOUT_SEC, env={"SEAT": agent})


async def read_queue(environment: BaseEnvironment) -> dict:
    found = json.loads(await ask_queue(environment, "dump"))
    assert isinstance(found, dict) and set(found) == {"whole", "damaged", "events"}
    return found


def archive_command(checkout: str) -> str:
    folder = Path(checkout)
    source = f"-C {shlex.quote(str(folder.parent))} -- {shlex.quote(folder.name)}"
    return (
        f"timeout -k 5 120 tar -czf - {source} | head -c {ARCHIVE_BYTES_MAX + 1} > {ARCHIVE};"
        f' code=${{PIPESTATUS[0]}}; printf "\\n%s %s" "$code" "$(wc -c < {ARCHIVE})"'
    )


async def bounded(transfer: Awaitable[None], what: str) -> None:
    try:
        async with asyncio.timeout(TRANSFER_TIMEOUT_SEC):
            await transfer
    except TimeoutError as error:
        raise BoxError(f"the {what} did not end in {TRANSFER_TIMEOUT_SEC} s") from error


async def fetch(environment: BaseEnvironment, size: int, path: str = ARCHIVE) -> bytes:
    with tempfile.TemporaryDirectory(prefix="mixswarm-") as folder:
        target = Path(folder) / "checkout.tar.gz"
        await bounded(environment.download_file(path, target), "download")
        data = target.read_bytes()
    if len(data) != size:
        raise BoxError(f"the archive has {len(data)} bytes here and {size} in the container")
    return data


async def save_checkout(environment: BaseEnvironment, checkout: str) -> tuple[dict, bytes]:
    if not checkout.startswith("/") or not Path(checkout).name:
        raise BoxError(f"the start directory {checkout!r} is not a checkout")
    try:
        said = await ask(environment, archive_command(checkout), ARCHIVE_TIMEOUT_SEC, user="root")
        code, size = (int(word) for word in said.split()[-2:])
        found: dict[str, Any] = {"path": checkout, "bytes": size, "limit": ARCHIVE_BYTES_MAX}
        if size > ARCHIVE_BYTES_MAX:
            command = (
                f"find {shlex.quote(checkout)} -printf '%s %y %p\\n' | head -c {LISTING_BYTES_MAX}"
            )
            listing = await ask(environment, command, ARCHIVE_TIMEOUT_SEC, user="root")
            return {**found, "saved": "listing", "problem": "the archive is above the limit"}, (
                listing.encode()
            )
        if code not in (0, 1):
            raise BoxError(f"tar ended with {code}: {said[-300:]}")
        data = await fetch(environment, size)
        problem = "a file changed during the copy" if code else ""
        found |= {"saved": "tar", "sha256": hashlib.sha256(data).hexdigest(), "problem": problem}
        return found, data
    finally:
        await environment.exec(f"rm -f {ARCHIVE}", user="root", timeout_sec=QUEUE_TIMEOUT_SEC)
