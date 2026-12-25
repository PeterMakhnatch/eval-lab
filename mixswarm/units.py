from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import sys
import time

FOLDER = "/opt/mixswarm/queue"
LOG = "events.jsonl"
HARNESS = "harness"
CLAIMS_MAX = 2
TITLE_MAX, NOTE_MAX, TEXT_MAX = 160, 1000, 240
UNITS_MAX, LISTED_MAX, NEWEST_MAX = 2000, 30, 20
LOG_BYTES_MAX, END_BYTES, ADD_BYTES_MAX = 4 << 20, 1 << 16, 1 << 20
LOCK_TRIES, LOCK_PAUSE_SEC = 600, 0.05
AGENT = re.compile(r"[A-Za-z0-9_-]{1,40}")
UNIT = re.compile(r"u[1-9][0-9]{0,8}")
KEYS = {"n", "time", "agent", "op", "unit", "text", "note"}
NEWS = ("add", "claim", "done", "release")
QUIET = ("ls", "refused")
USAGE = """  units add "TITLE" ["NOTE"]     add a unit; a title that exists returns that unit instead
  units add -f FILE              one title per line (FILE - reads stdin)
  units claim [ID]               take a unit (no ID: the oldest open one); at most 2 claims per agent
  units done ID "OUTCOME"        close a unit you hold, or an open one ("skipped: why")
  units release ID ["WHY"]       give back a unit you hold
  units ls [--new|--all]         open units and yours | changes since your last look | everything"""


class Stop(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def pause():
    time.sleep(LOCK_PAUSE_SEC)


def now():
    return time.time()


def clean(text, most):
    return " ".join(str(text).split())[:most]


def same(title):
    return " ".join(title.lower().split())


def lock(handle):
    for _ in range(LOCK_TRIES):
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pause()
    raise Stop(2, "another command holds the queue and does not end")


class Queue:
    def __init__(self):
        self.units, self.titles, self.events, self.ended = {}, {}, [], set()
        self.damaged, self.last, self.size, self.torn = 0, 0, 0, False

    def holds(self, agent):
        return [
            name
            for name, unit in self.units.items()
            if unit["who"] == agent and unit["state"] == "claimed"
        ]

    def oldest(self):
        return next((name for name, unit in self.units.items() if unit["state"] == "open"), "")

    def like(self, title):
        return self.titles.get(same(title), "")

    def word(self, name):
        unit = self.units[name]
        return "open" if unit["state"] == "open" else f"{unit['state']} by {unit['who']}"

    def allowed(self, event):
        op, agent = event["op"], event["agent"]
        unit = self.units.get(event["unit"])
        if op in ("start", "end", *QUIET):
            return True
        if op == "add":
            return unit is None and not self.like(event["text"]) and len(self.units) < UNITS_MAX
        if unit is None:
            return False
        if op == "claim":
            free = unit["state"] == "open" and agent not in self.ended
            return free and len(self.holds(agent)) < CLAIMS_MAX
        mine = unit["state"] == "claimed" and unit["who"] == agent
        if op == "done":
            return mine or unit["state"] == "open"
        return mine or (agent == HARNESS and unit["state"] == "claimed")

    def apply(self, event):
        op, name = event["op"], event["unit"]
        if op == "add":
            row = {"state": "open", "who": "", "title": event["text"], "outcome": ""}
            self.titles[same(event["text"])] = name
            self.units[name] = {**row, "note": event["note"], "by": event["agent"]}
        elif op == "claim":
            self.units[name].update(state="claimed", who=event["agent"])
        elif op == "done":
            self.units[name].update(state="done", who=event["agent"], outcome=event["text"])
        elif op == "release":
            self.units[name].update(state="open", who="")
        elif op == "end":
            self.ended.add(event["text"])
        self.events.append(event)
        self.last = max(self.last, event["n"])


def usable(event):
    if not isinstance(event, dict) or set(event) != KEYS:
        return False
    texts = all(isinstance(event[key], str) for key in ("agent", "op", "unit", "text", "note"))
    if not texts or type(event["n"]) is not int or type(event["time"]) not in (int, float):
        return False
    known = event["op"] in ("start", "end", *NEWS, *QUIET)
    named = UNIT.fullmatch(event["unit"]) or event["op"] not in NEWS
    return bool(known and named and AGENT.fullmatch(event["agent"]) and 0 < event["n"] < 10**9)


def replay(data):
    queue = Queue()
    queue.size, queue.torn = len(data), bool(data) and not data.endswith(b"\n")
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            event = None
        if usable(event) and queue.allowed(event):
            queue.apply(event)
        else:
            queue.damaged += 1
    return queue


def open_log(folder):
    path = os.path.join(folder, LOG)
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        handle = os.open(path, flags, 0o644)
    except OSError as error:
        raise Stop(2, f"cannot open {path}, the queue is damaged: {error.strerror}") from error
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise Stop(2, f"{path} is not a regular file (the queue is damaged)")
    return handle


def read_log(handle):
    size = os.fstat(handle).st_size
    if size > LOG_BYTES_MAX + END_BYTES:
        raise Stop(2, f"the queue has {size} bytes, the limit is {LOG_BYTES_MAX}")
    return os.pread(handle, size, 0)


class Desk:
    def __init__(self, handle, agent):
        self.handle, self.agent = handle, agent
        self.queue = replay(read_log(handle))

    def write(self, op, unit="", text="", note=""):
        queue = self.queue
        event = {"n": queue.last + 1, "time": now(), "agent": self.agent, "op": op, "unit": unit}
        event = {**event, "text": text, "note": note}
        data = b"\n" * queue.torn + json.dumps(event).encode() + b"\n"
        limit = LOG_BYTES_MAX // 2 if op in QUIET else LOG_BYTES_MAX
        if queue.size + len(data) > limit + END_BYTES * (self.agent == HARNESS):
            if op in QUIET:
                return
            raise Stop(2, "the queue is full")
        if os.write(self.handle, data) != len(data):
            raise Stop(2, "cannot write the queue (disk full?)")
        queue.size, queue.torn = queue.size + len(data), False
        queue.apply(event)

    def known(self, text):
        name = clean(text, 20).lower()
        name = f"u{name}" if name.isdigit() else name
        if name not in self.queue.units:
            raise Stop(1, f"no unit {name} (units ls --all)")
        return name

    def news(self):
        seen = [
            e["n"]
            for e in self.queue.events
            if (e["agent"], e["op"], e["text"]) == (self.agent, "ls", "--new")
        ]
        last = seen[-1] if seen else 0
        rows = [event for event in self.queue.events if event["n"] > last and event["op"] in NEWS]
        return [event for event in rows if event["agent"] != self.agent]


def add_one(desk, title, note):
    title = clean(title, TITLE_MAX)
    if not title:
        raise Stop(2, 'add "TITLE" ["NOTE"]')
    found = desk.queue.like(title)
    if found:
        return (
            False,
            found,
            f"exists {found} ({desk.queue.word(found)}) {desk.queue.units[found]['title']}",
        )
    if len(desk.queue.units) >= UNITS_MAX:
        raise Stop(1, f"the queue has {UNITS_MAX} units, the limit")
    name = f"u{max((int(unit[1:]) for unit in desk.queue.units), default=0) + 1}"
    desk.write("add", name, title, clean(note, NOTE_MAX))
    return True, name, f"added {name} {title}"


def add(desk, words, stdin):
    if words[:1] != ["-f"]:
        if len(words) not in (1, 2):
            raise Stop(2, 'add "TITLE" ["NOTE"]')
        return add_one(desk, words[0], words[1] if len(words) == 2 else "")[2]
    titles = [line for line in stdin.splitlines() if line.strip()]
    rows = [add_one(desk, title, "") for title in titles[:UNITS_MAX]]
    new = [name for fresh, name, _ in rows if fresh]
    old = list(dict.fromkeys(name for fresh, name, _ in rows if not fresh))
    span = f" ({new[0]}-{new[-1]})" if len(new) > 1 else f" ({new[0]})" if new else ""
    return f"added {len(new)}{span}" + (f", existing {len(old)} ({' '.join(old)})" if old else "")


def claim(desk, words, stdin):
    queue, agent = desk.queue, desk.agent
    if len(words) > 1:
        raise Stop(2, "claim [ID]")
    name = desk.known(words[0]) if words else ""
    mine = queue.holds(agent)
    if name in mine:
        return f"you already hold {name} {queue.units[name]['title']}"
    if agent in queue.ended:
        raise Stop(1, f"{agent} has ended")
    if len(mine) >= CLAIMS_MAX:
        raise Stop(
            1, f"you hold {len(mine)} claims ({' '.join(mine)}): finish or release one first"
        )
    name = name or queue.oldest()
    if not name:
        raise Stop(1, "no open unit; add one")
    if queue.units[name]["state"] != "open":
        raise Stop(1, f"{name} is {queue.word(name)}")
    desk.write("claim", name, queue.units[name]["title"])
    return f"claimed {name} {queue.units[name]['title']}"


def done(desk, words, stdin):
    if len(words) != 2 or not words[1].strip():
        raise Stop(2, 'done ID "OUTCOME" (one line: what you fixed, or why nothing)')
    name = desk.known(words[0])
    unit = desk.queue.units[name]
    if unit["state"] == "done":
        raise Stop(1, f"{name} is already done ({unit['who']}): {unit['outcome']}")
    if unit["state"] == "claimed" and unit["who"] != desk.agent:
        raise Stop(1, f"{name} is claimed by {unit['who']}, not you")
    desk.write("done", name, clean(words[1], TEXT_MAX))
    return f"done {name}"


def release(desk, words, stdin):
    if len(words) not in (1, 2):
        raise Stop(2, 'release ID ["WHY"]')
    name = desk.known(words[0])
    if name not in desk.queue.holds(desk.agent):
        raise Stop(1, f"{name} is {desk.queue.word(name)}, not claimed by you")
    desk.write("release", name, clean(words[1], TEXT_MAX) if len(words) == 2 else "")
    return f"released {name}"


def news_line(event):
    name, agent, text = event["unit"], event["agent"], event["text"]
    if event["op"] == "add":
        return f"+ {name} [{agent}] {text}"
    if event["op"] == "claim":
        return f"~ {name} claimed by {agent}"
    if event["op"] == "done":
        return f"= {name} [{agent}] done: {text}"
    return f"- {name} released by {agent}" + (f" ({text})" if text else "")


def counts(queue):
    states = [unit["state"] for unit in queue.units.values()]
    return [states.count(state) for state in ("open", "claimed", "done")]


def everything(queue):
    opened, claimed, closed = counts(queue)
    lines = [f"units {len(queue.units)}: open {opened}, claimed {claimed}, done {closed}"]
    for agent in sorted({unit["who"] for unit in queue.units.values()} - {""}):
        ends = sum(
            unit["who"] == agent and unit["state"] == "done" for unit in queue.units.values()
        )
        lines.append(f"{agent} holds {' '.join(queue.holds(agent)) or 'nothing'}, done {ends}")
    for name in list(queue.units)[: -NEWEST_MAX - 1 : -1]:
        unit = queue.units[name]
        end = f" -> {unit['outcome']}" if unit["state"] == "done" else ""
        lines.append(f"{name}  [{queue.word(name)}] {unit['title']}{end}")
    return "\n".join(lines)


def ls(desk, words, stdin):
    if words not in ([], ["--new"], ["--all"]):
        raise Stop(2, "ls takes no argument, --new or --all")
    queue, news = desk.queue, desk.news()
    desk.write("ls", "", "".join(words))
    if words == ["--new"]:
        lines = [f"{len(news)} new since your last look:", *map(news_line, news)]
        return "\n".join(lines) if news else "nothing new"
    if words == ["--all"]:
        return everything(queue)
    opened, claimed, closed = counts(queue)
    mine = " ".join(queue.holds(desk.agent)) or "none"
    lines = [f"open {opened}  claimed {claimed}  done {closed}  yours: {mine}"]
    free = [(name, unit) for name, unit in queue.units.items() if unit["state"] == "open"]
    for name, unit in free[:LISTED_MAX]:
        note = f" - {unit['note']}" if unit["note"] else ""
        lines.append(f"{name}  {unit['title']}{note}  (added by {unit['by']})")
    if len(free) > LISTED_MAX:
        lines.append(
            f"... {len(free) - LISTED_MAX} more open (units claim with no id takes the oldest)"
        )
    return "\n".join(lines)


def start(desk, words, stdin):
    if words or desk.queue.events or desk.queue.damaged:
        raise Stop(2, "the queue has started already")
    desk.write("start")
    return "started"


def end(desk, words, stdin):
    if len(words) != 2 or not AGENT.fullmatch(words[0]):
        raise Stop(2, "end AGENT WHY")
    held = desk.queue.holds(words[0])
    for name in held:
        desk.write("release", name, clean(f"{words[0]} {words[1]}", TEXT_MAX))
    desk.write("end", "", words[0])
    return json.dumps(held)


def dump(desk, words, stdin):
    events = desk.queue.events
    whole = [event["n"] for event in events] == list(range(1, len(events) + 1))
    whole = whole and bool(events) and events[0]["op"] == "start" and not desk.queue.damaged
    return json.dumps({"whole": whole, "damaged": desk.queue.damaged, "events": events})


COMMANDS = {"add": add, "claim": claim, "done": done, "release": release, "ls": ls}
HARNESS_COMMANDS = {"start": start, "end": end, "dump": dump}


def titles_of(words, stdin):
    if words[:2] != ["add", "-f"]:
        return ""
    if len(words) != 3:
        raise Stop(2, "add -f FILE")
    try:
        if words[2] == "-":
            text = stdin.read(ADD_BYTES_MAX + 1)
        else:
            with open(words[2], encoding="utf-8", errors="replace") as file:
                text = file.read(ADD_BYTES_MAX + 1)
    except OSError as error:
        raise Stop(2, f"cannot read {words[2]}: {error.strerror}") from error
    if len(text) > ADD_BYTES_MAX:
        raise Stop(2, "add -f takes at most 1 MB of titles at a time")
    return text


def serve(words, agent, folder, stdin):
    if not AGENT.fullmatch(agent):
        raise Stop(2, "AGENT_ID is not set or not usable")
    commands = {**COMMANDS, **(HARNESS_COMMANDS if agent == HARNESS else {})}
    if not words or words[0] not in commands:
        raise Stop(2, f"unknown command {' '.join(words[:1])!r}\n{USAGE}")
    text = titles_of(words, stdin)
    handle = open_log(folder)
    try:
        lock(handle)
        desk = Desk(handle, agent)
        try:
            answer = commands[words[0]](desk, words[1:], text)
        except Stop as stop:
            if stop.code == 1:
                name = clean(words[1], 20) if len(words) > 1 else ""
                desk.write("refused", name, clean(f"{words[0]}: {stop}", TEXT_MAX))
            raise
        news = 0 if words[0] in ("ls", *HARNESS_COMMANDS) else len(desk.news())
    finally:
        os.close(handle)
    return answer + (f"\n({news} new: units ls --new)" if news else "")


def main(words, agent, folder, stdin, out, err):
    if words[:1] in (["help"], ["-h"], ["--help"]):
        print(USAGE, file=out)
        return 0
    try:
        print(serve(words, agent, folder, stdin), file=out)
    except Stop as stop:
        print(f"units: {stop}", file=err)
        return stop.code
    except OSError as error:
        print(f"units: the queue does not answer: {error}", file=err)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(
        main(
            sys.argv[1:], os.environ.get("AGENT_ID", ""), FOLDER, sys.stdin, sys.stdout, sys.stderr
        )
    )
