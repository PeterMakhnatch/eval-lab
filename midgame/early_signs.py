import re
from dataclasses import dataclass, field
from functools import lru_cache

COMMAND_CHARS = 600
NAME_CHARS = 80
SIGN_HEADS = ("runs inline ", "reads a ", "writes a ", "installs a ", "runs ", "names ")

TOKEN = re.compile(
    r"""(?P<space>(?:[ \t\r]|\\\n)+)
    |(?P<comment>(?<![^\s;|&()])\#[^\n]*)
    |(?P<heredoc><<-?[ \t]*(?:'[^'\n]+'|"[^"\n]+"|\w+))
    |(?P<string><<<)
    |(?P<copy>\d*[<>]&(?:\d+|-))
    |(?P<output>(?:\d+|&)?>[>|]?)
    |(?P<input>\d*<(?![<(]))
    |(?P<line>\n)
    |(?P<split>[;|&()]+)
    |(?P<word>(?:\\.|'[^']*(?:'|\Z)|"(?:\\.|[^"\\])*(?:"|\\?\Z)|[^\s;|&()<>'"\\])+)
    |(?P<other>.)""",
    re.VERBOSE | re.DOTALL,
)
QUOTES = re.compile(r"\\(.)|['\"]", re.DOTALL)
ABSOLUTE = re.compile(r"(?<![\w/.~*)\]}$-])/(?:[\w.+@-]+/)*[\w.+@-]+")
RELATIVE = re.compile(r"(?![-.])(?:[\w.+@~-]+/)*[\w.+@-]*\.[A-Za-z]\w{0,9}")
QUOTED = re.compile(r"'([^'\s]+)'|\"([^\"\s]+)\"")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
PROGRAM = re.compile(r"[\w.+\[-]+")
VERSIONED = re.compile(r"\A(python|pip|ruby|perl|node)[\d.]*\Z")
WRAPPER_ARGUMENT = re.compile(r"-.*|\d+(?:\.\d+)?[smhd]?")
INLINE_OPTION = re.compile(r"-\w*[ce]")


def names_in(text: str) -> frozenset[str]:
    return frozenset(text.split())


OPENERS = names_in("if then elif else do while until ! {")
NO_PROGRAM = names_in("for case select function done fi esac } in")
WRAPPERS = names_in("sudo timeout nohup time env nice exec command")
READERS = names_in(
    "cat head tail less more grep egrep sed awk cut sort uniq wc nl tac file strings xxd od"
    " hexdump diff cmp jq zcat stat"
)
SCRIPT_FIRST = names_in("grep egrep sed awk jq")
WRITERS = names_in("tee cp mv touch truncate dd ln rsync patch")
INSTALLERS = names_in("apt apt-get apk yum dnf pip uv npm yarn conda mamba brew cargo gem go")
INTERPRETERS = names_in("python perl ruby node Rscript bash sh")


@dataclass
class Segment:
    words: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    heredoc: bool = False


def segments_of(command: str) -> list[Segment]:
    segments, waiting, target, place = [Segment()], [], "", 0
    for _ in range(len(command)):
        if (found := TOKEN.match(command, place)) is None:
            break
        kind, text, place = found.lastgroup, found.group(), found.end()
        if kind in ("output", "input"):
            target = kind
        elif kind == "heredoc":
            segments[-1].heredoc = True
            waiting.append(text.lstrip("<- \t").strip("'\""))
        elif kind in ("line", "split"):
            segments.append(Segment())
            target = ""
            for word in waiting if kind == "line" else ():
                end = re.compile(rf"^\t*{re.escape(word)}[ \t]*$", re.MULTILINE)
                closed = end.search(command, place)
                place = closed.end() if closed else len(command)
            waiting = [] if kind == "line" else waiting
        elif kind == "word":
            word = QUOTES.sub(r"\1", text)
            last = segments[-1]
            {"output": last.outputs, "input": last.inputs, "": last.words}[target].append(word)
            target = ""
    assert place == len(command), "the scan did not reach the end of the command"
    return segments


def program_of(words: list[str]) -> tuple[str, list[str]]:
    assert all(type(word) is str for word in words)
    wrapped = False
    for place, word in enumerate(words):
        if word in NO_PROGRAM:
            return "", []
        if word in OPENERS or ASSIGNMENT.match(word):
            continue
        if word in WRAPPERS or (wrapped and WRAPPER_ARGUMENT.fullmatch(word)):
            wrapped = True
            continue
        name = VERSIONED.sub(r"\1", word.rsplit("/", 1)[-1][:NAME_CHARS])
        return (name, words[place + 1 :]) if PROGRAM.fullmatch(name) else ("", [])
    return "", []


def is_path(word: str) -> bool:
    return bool(ABSOLUTE.fullmatch(word) or RELATIVE.fullmatch(word)) and not is_device(word)


def is_device(word: str) -> bool:
    return word.startswith("/dev/")


def classes_of(segment: Segment, program: str, rest: list[str]) -> set[str]:
    assert program or not rest, "words without a program"
    found = set()
    operands = [word for word in rest if not word.startswith("-")]
    files = [word for word in operands[program in SCRIPT_FIRST :] if is_path(word)]
    edits = program == "sed" and any(word.startswith("-i") for word in rest)
    if (program in READERS and files) or any(not is_device(word) for word in segment.inputs):
        found.add("reads a file")
    redirects = any(not is_device(word) for word in segment.outputs)
    if redirects or edits or (program in WRITERS and operands):
        found.add("writes a file")
    module = program == "python" and "-m" in rest and "pip" in rest
    if (program in INSTALLERS or module) and {"install", "add"} & set(rest):
        found.add("installs a package")
    if program in INTERPRETERS:
        inline = any(INLINE_OPTION.fullmatch(word) for word in rest)
        if inline or segment.heredoc or "-" in rest:
            found.add("runs inline code")
    return found


@lru_cache(maxsize=4096)
def signs_of(command: str) -> frozenset[str]:
    text, signs = command[:COMMAND_CHARS], set()
    paths = [path for path in ABSOLUTE.findall(text) if not is_device(path)]
    quoted = [one or two for one, two in QUOTED.findall(text)]
    for segment in segments_of(text):
        program, rest = program_of(segment.words)
        if program:
            signs.add(f"runs {program}")
        signs |= classes_of(segment, program, rest)
        paths += [w for w in (*rest, *segment.outputs, *segment.inputs) if is_path(w)]
    paths += [word for word in quoted if RELATIVE.fullmatch(word)]
    names = {path.rsplit("/", 1)[-1].rstrip(".") for path in paths}
    signs |= {f"names {name[:NAME_CHARS]}" for name in names if name}
    assert all(sign.startswith(SIGN_HEADS) for sign in signs)
    return frozenset(signs)


def kind_of(sign: str) -> int:
    assert sign.startswith(SIGN_HEADS)
    return next(number for number, head in enumerate(SIGN_HEADS) if sign.startswith(head))
