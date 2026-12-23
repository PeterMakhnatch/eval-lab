import shlex
from dataclasses import dataclass

HEAD_BYTES = 4000
TAIL_BYTES = 6000
COMMAND_TIMEOUT_SEC = 120
MARK = "\x1e\x1fmidgame\x1f\x1e"
MARK_OCTAL = "\\036\\037midgame\\037\\036"

BASELINE = 'for d in /proc/[0-9]*; do p=${d#/proc/}; [ "$p" = "$$" ] || printf "%s " "$p"; done'

SWEEP = r"""
mine() { q=$1; while [ "$q" -gt 1 ] 2>/dev/null; do [ "$q" = "$$" ] && return 0
  read -r line < "/proc/$q/stat" || return 0; line=${line##*) }; set -- $line; q=$2; done; return 1; }
names=
for turn in 1 2 3; do found=
  for d in /proc/[0-9]*; do p=${d#/proc/}
    case " $BASE " in *" $p "*) continue ;; esac
    mine "$p" && continue
    read -r line < "$d/stat" || continue; line=${line##*) }; [ "${line%% *}" = Z ] && continue
    name=$(tr '\0' ' ' < "$d/cmdline" | head -c 60)
    kill -9 "$p" && found=1 && names="$names$name; "
  done
  [ -z "$found" ] && break
done 2>/dev/null
"""


@dataclass(frozen=True)
class Outcome:
    code: int
    output: str
    stopped: str


def wrap(command: str, baseline: str, timeout_sec: int = COMMAND_TIMEOUT_SEC) -> str:
    assert command.strip(), "an empty command cannot run"
    assert all(part.isdigit() for part in baseline.split()), "the baseline is a list of process ids"
    assert 0 < timeout_sec <= 3600
    return "\n".join(
        [
            f"BASE={shlex.quote(baseline)}; pipe=/dev/shm/midgame.$$; mkfifo $pipe",
            f"{{ head -c {HEAD_BYTES}; printf '{MARK_OCTAL}'; tail -c {TAIL_BYTES}; }} < $pipe & reader=$!",
            f"timeout -k 5 {timeout_sec} bash -c {shlex.quote(command)} > $pipe 2>&1 < /dev/null; code=$?",
            SWEEP.strip(),
            f"wait $reader; rm -f $pipe; printf '{MARK_OCTAL}%s' \"$names\"; exit $code",
        ]
    )


def unwrap(raw: str, code: int) -> Outcome:
    parts = raw.split(MARK)
    if len(parts) < 3:
        return Outcome(code, raw[: HEAD_BYTES + TAIL_BYTES], "")
    head, tail, stopped = parts[0], MARK.join(parts[1:-1]), parts[-1].strip()
    cut = "\n[a part of the output may be cut here]\n" if tail else ""
    return Outcome(code, head + cut + tail, stopped)


def render(outcome: Outcome) -> str:
    lines = [f"Exit code: {outcome.code}"]
    if outcome.code == 124:
        lines.append(f"The command was stopped after {COMMAND_TIMEOUT_SEC} s.")
    if outcome.stopped:
        lines.append(f"Background processes that were stopped: {outcome.stopped}")
    lines.append(f"Output:\n{outcome.output}" if outcome.output.strip() else "No output.")
    return "\n".join(lines)
