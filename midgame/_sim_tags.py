import asyncio
import json
import random
import tempfile
from pathlib import Path
from typing import Any, cast

from midgame import play
from midgame._sim_agent import Lab, run_trial
from midgame._sim_fakes import MODEL, Result, patched
from midgame.chat import Reply
from midgame.harbor_agent import MidgameAgent
from midgame.shell import Outcome

TAGS = ("</parameter>", "</invoke>", "</reasoning_effort>", "</br>")
GAPS = ("", "\n", " ", "\n\n", " \n")
PLAIN = (
    "ls -la",
    "python3 solve.py sheet1 90",
    "cat > a.html <<'EOF'\n<b>x</b>\nEOF",
    "cat <<-END-1 > a\n\tx </br>\n\tEND-1\necho 1",
    'cat <<"A B" <<C\nx\nA B\ny </b>\nC',
    "cat <<\\EOF\n</invoke>\nEOF\nwc a",
    "grep -c '</b>' a.html",
    "cat <<< word",
    "cat <<'end </html>'\nx\nend </html>",
    "cat <<-'</b>'\nx\n\t</b>",
    "cat <<'E '\nx\nE ",
    "echo 'a<<b'",
    "wc -l \\\n  a.txt",
    'echo "a <<b"',
    "cat <<< '<<EOF'",
    "cat <<E'OF'\nE\nEOF",
    "cat > a.py <<'E'\n# it's `1<<n`\nx = 1 << n\nE\npython3 a.py",
    "echo '# `<<b' <<A\nx <<B\nA",
    "cat <<'' > a\nx\n\nwc a",
    "echo 'a<<b' <<A 'c'\nx\nA",
)
LEFT = (
    "(( n = 1 << 2 ))\ncat <<'END</invoke>'\n2\nEND</invoke>",
    "grep -v \\<<<'END</invoke>'\nbody\nEND</invoke>",
    "(( n = 1 << 2 ))\necho 'open\n2\n</invoke>",
    "(\\\n( n = 1 << m ))\ncat <<'END</invoke>'\nm\nEND</invoke>",
    "n=$(( 1 << m ))\ncat <<'END</invoke>'\nm\nEND</invoke>",
    "n=$[ 1 << m ]\ncat <<'END</invoke>'\nm\nEND</invoke>",
    "a[1<<m]=3\ncat <<'END</invoke>'\nm]=3\nEND</invoke>",
    "let n=1<<m\ncat <<'END</invoke>'\nm\nEND</invoke>",
    "cat <(cat <<A)\necho 'open\nA\n</invoke>",
    "cat <<$'X</invoke>'\n$X</invoke>\nX</invoke>",
    "cat <<A \\\n<<'</invoke>'\nA\nbody\n</invoke>",
    "cat <\\\n<A\n</invoke>",
    "cat <\\\n\\\n<A\n</invoke>",
    "cat <<EOF\nE\\\nOF\ncat <<A\nEOF\n</invoke>",
    "echo $(pwd) 'open </invoke>",
    "echo `pwd` 'open </invoke>",
    "echo $'open </invoke>",
    "echo a # b\necho 'open </invoke>",
    'echo "open </invoke>',
    "echo $(pwd)</invoke>",
    "echo `pwd`</invoke>",
    "echo a # b\necho c</invoke>",
    'cat <<"E\\OF"\ntext\nE\\OF\n</invoke>',
    "cat <<'</b>'\nx\n</b>",
    "cat <<'E </a> </b>'\nx\nE </a> </b>",
    "cat <<E'OF'\nE\n</br>",
    "cat <<EOF\nx \\\nEOF\n</br>",
    "# x <<EOF\ncat <<A\nEOF\n</br>",
    "echo 'a' <<B\n'\n</br>",
    'echo "$(cat <<A\nx\n</br>',
    "echo \\' <<A\n</br>'\n</br>",
    "cat > a.html <<'EOF'\n<b>x</b>",
    "cat > a.html <<EOF\n<p>\n</p>\n</br>",
    "cat <<-EOF\n\tx\n\t</invoke>",
    "cat <<EOF\nx\n\tEOF\n</parameter>",
    "cat <<A <<B\nx\nA\n</parameter>",
    "cat <<A\nx\nA\ncat <<B\n</br>",
    "echo '</parameter>'",
    'echo "</br>"',
    "echo '<b>\n</b>'",
    "</parameter>",
    "</parameter>\n</invoke>",
    "ls <br>",
    "ls <br/>",
    "ls </a b>",
    'ls </a href="x">',
)
STEP_KEYS = ("index", "reply", "command", "code", "stopped", "observation", "image")
TRIALS = 6


class Talk:
    def __init__(self, texts: list[str]) -> None:
        self.texts = [*texts, "TASK COMPLETE"]

    async def ask(self, text: str) -> Reply:
        assert text
        return Reply(self.texts.pop(0), "m", 10, 0, 5)


def played(texts: list[str], *words: bool) -> tuple[list[str], dict]:
    ran: list[str] = []

    async def execute(command: str) -> Outcome:
        ran.append(command)
        return Outcome(0, "ok", "")

    async def snapshot(_step: int) -> str:
        return ""

    record = play.Record("s", ["Task:\n\nx"], 0)
    asyncio.run(play.play(Talk(texts), execute, snapshot, record, play.STEPS_MAX, *words))
    return ran, record.as_dict()


def cases(rng: random.Random) -> list[tuple[str, str, int]]:
    found = [(f"{PLAIN[0]}{tag}", PLAIN[0], 1) for tag in TAGS]
    for command in PLAIN:
        count = rng.randint(1, 4)
        tail = "".join(f"{rng.choice(GAPS)}{rng.choice(TAGS)}" for _ in range(count))
        gap = "\n" if command.count("\n") else rng.choice(GAPS)
        found += [(command, command, 0), (f"{command}{gap}{tail}", command, count)]
    found.append((f"ls{'</br>' * 10}", "ls</br></br>", 8))
    return list(dict.fromkeys(found + [(command, command, 0) for command in LEFT]))


def check_play(result: Result) -> None:
    rng = random.Random(f"midgame-tags/{result.seed}")
    table = cases(rng)
    commands = [given for given, _, _ in table]
    result.require("play.tags", "each_case_counts_once", len(set(commands)) == len(commands))
    rng.shuffle(table)
    texts = [f"Next.\n```bash\n{given}\n```" for given, _, _ in table]
    texts.insert(3, "no command here")
    ran, record = played(texts, True)
    for (given, wanted, _), command in zip(table, ran, strict=True):
        invariant = "a_text_that_belongs_to_the_command_stays" if given == wanted else "a_tag_goes"
        result.require("play.tags", invariant, command == wanted, (given, command))
    counts = [step["tags_removed"] for step in record["steps"]]
    wanted_counts = [count for _, _, count in table]
    wanted_counts.insert(3, 0)
    result.require("play.tags", "each_step_has_its_count", counts == wanted_counts, counts)
    good = [step["reply"] for step in record["steps"]] == texts
    result.require("play.tags", "the_reply_stays_as_it_came", good)
    for words in ((), (False,)):
        ran, record = played(texts, *words)
        good = ran == [given for given, _, _ in table]
        good = good and all(tuple(step) == STEP_KEYS for step in record["steps"])
        result.require("play.tags", "without_the_option_nothing_changes", good, ran[:4])
    result.scenarios += 3


def check_agent(result: Result) -> None:
    for option in ({}, {"strip_tags": False}, {"strip_tags": True}):
        with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
            trials = Result(result.seed)
            lab = Lab(trials, Path(raw).resolve())
            lab.home.mkdir()
            state, job = lab.root / "tasks" / "alpha-task", lab.root / "jobs" / "tags"
            config = {"model_name": MODEL, "kwargs": {"steps_max": 6, "resume": False, **option}}
            for _ in range(TRIALS):
                run_trial(lab, job, state, config, "restart")
            texts = [path.read_text() for path in job.glob("*/agent/midgame-record.json")]
        steps = [step for text in texts for step in json.loads(text)["steps"]]
        marked = ["tags_removed" in step for step in steps]
        good = bool(marked) and set(marked) == {option.get("strip_tags", False)}
        wrong = [violation.format() for violation in trials.violations[:3]]
        case = (option, marked, wrong)
        result.require("play.tags", "the_agent_passes_the_option", good and not wrong, case)
    for value in ("false", 1, None):
        try:
            MidgameAgent(Path("/tmp/x/agent"), model_name=MODEL, strip_tags=cast(Any, value))
            good = False
        except ValueError:
            good = True
        result.require("play.tags", "a_wrong_option_is_refused", good, value)


def tags_world(result: Result) -> None:
    check_play(result)
    check_agent(result)


def tags_cases(result: Result) -> None:
    stays = "a_text_that_belongs_to_the_command_stays"
    for bug, wanted in (
        ((play, "fixed_length", lambda _: 0), stays),
        ((play, "strip_closing_tags", lambda command: (command, 0)), "a_tag_goes"),
        ((play, "TAGS_MAX", 9), "a_tag_goes"),
    ):
        planted = Result(result.seed)
        with patched(bug):
            check_play(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("play.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
