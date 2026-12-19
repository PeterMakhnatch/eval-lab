from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

LOG_NAME = "flight.jsonl"
MAX_SCRIPT_BYTES = 1 << 20
MAX_CMD_CHARS = 4000
MAX_TAIL_CHARS = 1500
MAX_BASE_ARGS = 64
MAX_IMPORT_LINES = 20_000
CLOCK_VERSION = "writer-halfway-v1"
CLOCK_ENV = "RS_WRITER_CLOCK_NS"
SECOND = 1_000_000_000


def writer_prompt(prompt: str, seconds: float | None) -> str:
    if seconds is None:
        return prompt
    assert 0 < seconds <= 86400
    return (f"This writer call has a {seconds:g} s time limit. Reserve the last {seconds / 4:g} s "
            "for checks, required pushes and your final response. In the second half, the host reports "
            "estimated time left on stderr after seat-sh commands.\n\n" + prompt)


def harness_env(source: dict[str, str], harness: str, stem: str, seconds: float | None) -> dict[str, str]:
    env: dict[str, str] = {**source, "RS_HARNESS": harness, "RS_STEM": stem}
    env.pop(CLOCK_ENV, None)
    if seconds is not None:
        assert 0 < seconds <= 86400
        env[CLOCK_ENV] = f"{time.monotonic_ns()}:{max(1, int(seconds * SECOND))}"
    return env


def _clock_notice(value: str) -> str:
    if not value or len(value) > 48:
        return ""
    start, _, allowance = value.partition(":")
    if not (value.isascii() and start.isdigit() and allowance.isdigit()):
        return ""
    budget = int(allowance)
    elapsed = time.monotonic_ns() - int(start)
    if not 0 < budget <= 86400 * SECOND or elapsed * 2 < budget:
        return ""
    seconds = max(0, budget - elapsed) // SECOND
    left = f"about {seconds} s" if seconds else "less than 1 s"
    return f"Writer clock estimates {left} left for this call."


def append(log: Path, record: dict[str, Any]) -> None:
    line = (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, line)
    finally:
        os.close(fd)


def _tail(data: bytes) -> str:
    return data[-4 * MAX_TAIL_CHARS :].decode("utf-8", errors="replace")[-MAX_TAIL_CHARS:]


def record(log: Path, seat: str, base: Sequence[str], user: Sequence[str]) -> int:
    assert seat and 0 < len(base) <= MAX_BASE_ARGS
    if user:
        text, child, script = " ".join(user), [*base, "-c", " ".join(user)], None
    else:
        script = sys.stdin.buffer.read(MAX_SCRIPT_BYTES + 1)
        if len(script) > MAX_SCRIPT_BYTES:
            print(f"seat-sh: script exceeds {MAX_SCRIPT_BYTES} bytes", file=sys.stderr)
            return 2
        text, child = script.decode("utf-8", errors="replace"), [*base, "-s"]
    rid, started = secrets.token_hex(6), time.time()
    head = {"id": rid, "seat": seat, "agent": os.environ.get("AGENT_ID", ""), "stem": os.environ.get("RS_STEM", ""),
            "harness": os.environ.get("RS_HARNESS", "")}
    append(log, {**head, "ev": "cmd_start", "t": round(started, 3), "via": "stdin" if script is not None else "args",
                 "cmd": text[:MAX_CMD_CHARS], "cmd_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()})
    env = os.environ.copy() if CLOCK_ENV in os.environ else None
    clock = env.pop(CLOCK_ENV) if env is not None else ""
    done = subprocess.run(child, input=script, stdin=None if script is not None else sys.stdin,
                          capture_output=True, check=False, env=env)
    sys.stdout.buffer.write(done.stdout)
    sys.stdout.flush()
    sys.stderr.buffer.write(done.stderr)
    sys.stderr.flush()
    ended = time.time()
    append(log, {**head, "ev": "cmd_end", "t": round(ended, 3), "rc": done.returncode,
                 "seconds": round(ended - started, 3), "out_bytes": len(done.stdout), "err_bytes": len(done.stderr),
                 "tail": _tail(done.stdout + done.stderr)})
    if notice := _clock_notice(clock):
        with contextlib.suppress(OSError):
            prefix = "\n" if done.stderr and not done.stderr.endswith(b"\n") else ""
            print(prefix + notice, file=sys.stderr, flush=True)
    return done.returncode


def _swarm_events(path: Path, seat: str) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:MAX_IMPORT_LINES]:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("ts"), int | float):
            extra = {key: value for key, value in event.items() if key not in ("ts", "event", "agent")}
            rows.append({"ev": f"swarm_{event.get('event')}", "t": round(event["ts"], 3), "seat": seat,
                         "agent": event.get("agent") or "", **extra})
    return rows


def _queue_events(path: Path, seat: str) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:MAX_IMPORT_LINES]:
        parts = line.split("\t")
        if len(parts) == 5 and parts[0].isdigit():
            rows.append({"ev": f"queue_{parts[2]}", "t": int(parts[0]), "seat": seat, "agent": parts[1],
                         "unit": parts[3], "text": parts[4][:MAX_CMD_CHARS]})
    return rows


def import_harness_events(out_dir: Path, seats: dict[str, str]) -> int:
    rows: list[dict[str, Any]] = []
    for stem, seat in sorted(seats.items()):
        root = out_dir / f"swarm-{stem}"
        if (root / "events.jsonl").is_file():
            rows.extend({**row, "stem": stem, "harness": "swarm"} for row in _swarm_events(root / "events.jsonl", seat))
        if (root / "queue" / "units" / "events.log").is_file():
            rows.extend({**row, "stem": stem, "harness": "swarm"} for row in _queue_events(root / "queue" / "units" / "events.log", seat))
    for row in sorted(rows, key=lambda item: (item["t"], item["ev"])):
        append(out_dir / LOG_NAME, row)
    return len(rows)


def read(path: Path) -> list[dict[str, Any]]:
    rows = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[:MAX_IMPORT_LINES * 8]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("t"), int | float):
            rows.append(row)
    return sorted(rows, key=lambda item: item["t"])


def summarize(path: Path) -> dict[str, Any]:
    rows = read(path)
    starts = {row["id"]: row for row in rows if row.get("ev") == "cmd_start" and "id" in row}
    ends = {row["id"]: row for row in rows if row.get("ev") == "cmd_end" and "id" in row}
    per_seat: dict[str, dict[str, int]] = {}
    for rid, start in starts.items():
        seat = per_seat.setdefault(start.get("seat", ""), {"commands": 0, "failed": 0, "unfinished": 0})
        seat["commands"] += 1
        end = ends.get(rid)
        seat["unfinished"] += end is None
        seat["failed"] += end is not None and end.get("rc") != 0
    queue = sum(str(row.get("ev", "")).startswith("queue_") for row in rows)
    return {"commands": len(starts), "unfinished": len(set(starts) - set(ends)), "queue_events": queue, "seats": per_seat}


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        log = base / LOG_NAME
        os.environ["RS_STEM"], os.environ["AGENT_ID"] = "writer", "a1"
        sink = io.TextIOWrapper(io.BytesIO())
        try:
            with contextlib.redirect_stderr(sink):
                assert record(log, "solo", ["sh"], ["echo hi >&2; exit 3"]) == 3
        finally:
            del os.environ["RS_STEM"], os.environ["AGENT_ID"]
        rows = read(log)
        assert [row["ev"] for row in rows] == ["cmd_start", "cmd_end"] and rows[1]["rc"] == 3
        assert rows[0]["agent"] == "a1" and rows[0]["stem"] == "writer" and rows[1]["tail"] == "hi\n"
        append(log, {"ev": "cmd_start", "id": "hung", "t": time.time(), "seat": "storage"})
        swarm = base / "swarm-writer" / "queue" / "units"
        swarm.mkdir(parents=True)
        (swarm / "events.log").write_text("1796706797\ta1\tadd\tu1\tfix a\nbad line\n1796706798\ta0\tclaim\tu1\tfix a\n", encoding="utf-8")
        (base / "swarm-writer" / "events.jsonl").write_text(json.dumps({"ts": 1796706796.5, "event": "start", "agent": "a0", "slot": 0}) + "\n", encoding="utf-8")
        assert import_harness_events(base, {"writer": "solo"}) == 3
        summary = summarize(log)
        assert summary["commands"] == 2 and summary["unfinished"] == 1 and summary["queue_events"] == 2, summary
        assert summary["seats"]["solo"] == {"commands": 1, "failed": 1, "unfinished": 0}, summary


def main(argv: Sequence[str]) -> int:
    assert len(argv) >= 4, "usage: flight.py LOG SEAT COUNT BASE... [ARGS...]"
    count = int(argv[2])
    return record(Path(argv[0]), argv[1], argv[3 : 3 + count], argv[3 + count :])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
