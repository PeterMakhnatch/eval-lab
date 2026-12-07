from __future__ import annotations

import argparse
import ast
import json
import os
import posixpath
import re
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from .rt_common import canon

_DYNAMIC = '\x00'
_UNKNOWN_ENV = 'undetermined PYTHONOPTIMIZE'
_REDIRECT = re.compile(r'(?:[0-9]*)(<<<|<<-|<<|>>|>&|<&|<>|>\||[<>])|(&>>?)')
_PIECE = re.compile(r'''(?P<single>'[^']*')|(?P<double>"(?:\\.|[^"\\])*")|(?P<escape>\\.)|(?P<sub>\$\([^()\n]*\)|`[^`]*`)|(?P<bare>[^ \t\r\n'"\\<>;&|()`$]+|\$)''', re.DOTALL)
_ASSIGNMENT = re.compile(r'[a-zA-Z_][a-zA-Z_0-9]*=')
_CONTROL = re.compile(r'&&|\|\||\|&|[;&|\n]')


def _word(text: str, pos: int) -> tuple[str, int]:
    parts: list[str] = []
    start = pos
    while match := _PIECE.match(text, pos):
        piece = match[0]
        if match.lastgroup == 'single':
            piece = piece[1:-1]
        elif match.lastgroup == 'double':
            piece = re.sub(r'\\([$`"\\\n])|([$`])',
                           lambda m: _DYNAMIC if m[2] else m[1].strip('\n'), piece[1:-1])
        elif match.lastgroup == 'escape':
            piece = piece[1:].strip('\n')
        elif match.lastgroup == 'sub' or piece == '$' or piece.startswith('~') or any(c in piece for c in '*?['):
            piece = _DYNAMIC
        parts.append(piece)
        pos = match.end()
    if pos == start:
        raise ValueError('unsupported shell quoting or grouping in launcher')
    return ''.join(parts), pos


def _heredocs(text: str, pos: int, pending: list[tuple[str, str]]) -> int:
    for operator, delimiter in pending:
        while pos < len(text):
            end = text.find('\n', pos)
            end = len(text) if end == -1 else end
            row = text[pos:end]
            pos = min(len(text), end + 1)
            if (row.lstrip('\t') if operator == '<<-' else row) == delimiter:
                break
        else:
            raise ValueError('unterminated here-document in launcher')
    return pos


def _segments(text: str) -> Iterator[tuple[int, list[str], int, str]]:
    words: list[str] = []
    pending: list[tuple[str, str]] = []
    redirect = ''
    assignments = pos = 0
    line = first = 1
    while pos < len(text):
        start = pos
        if text[pos] in ' \t\r':
            pos += 1
        elif text.startswith('\\\n', pos):
            pos += 2
        elif text[pos] == '#':
            pos = text.find('\n', pos)
            pos = len(text) if pos == -1 else pos
        elif redir := _REDIRECT.match(text, pos):
            redirect = redir[1] or redir[2]
            pos = redir.end()
        elif control := _CONTROL.match(text, pos):
            if redirect:
                raise ValueError(f'missing redirection target on launcher line {line}')
            if words:
                yield first, words, assignments, control[0]
            words, assignments, pos = [], 0, control.end()
            if control[0] == '\n' and pending:
                pos = _heredocs(text, pos, pending)
                pending.clear()
        else:
            word, pos = _word(text, pos)
            if redirect:
                if redirect in ('<<', '<<-'):
                    pending.append((redirect, word))
                redirect = ''
            else:
                if not words:
                    first = line
                if len(words) == assignments and _ASSIGNMENT.match(text, start):
                    assignments += 1
                if len(words) >= 4096:
                    raise ValueError(f'too many words on launcher line {first}')
                words.append(word)
        line += text.count('\n', start, pos)
    if pending or redirect:
        raise ValueError('incomplete redirection in launcher')
    if words:
        yield first, words, assignments, ''


def _environment(argv: list[str], pos: int, value: str) -> tuple[int, str]:
    pos += 1
    while pos < len(argv):
        arg = argv[pos]
        if arg == '--':
            pos += 1
            break
        if arg in ('-i', '-', '--ignore-environment'):
            value = ''
        elif arg in ('-u', '--unset') and pos + 1 < len(argv):
            pos += 1
            if argv[pos] == 'PYTHONOPTIMIZE':
                value = ''
        elif arg.startswith('--unset='):
            if arg == '--unset=PYTHONOPTIMIZE':
                value = ''
        else:
            break
        pos += 1
    while pos < len(argv) and _ASSIGNMENT.match(argv[pos]):
        if argv[pos].startswith('PYTHONOPTIMIZE='):
            value = argv[pos].partition('=')[2]
        pos += 1
    return pos, value


def _shell_commands(text: str, inherited: str | None) -> Iterator[tuple[int, list[str], str]]:
    local, exported = inherited or '', inherited is not None
    depth, previous = 0, ''
    for line, argv, pos, terminator in _segments(text):
        keyword = argv[0]
        if keyword in ('fi', 'done', 'esac'):
            depth = max(0, depth - 1)
        if keyword in ('if', 'for', 'while', 'until', 'case'):
            depth += 1
        conditional = depth > 0 or previous in ('&&', '||', '|', '|&')
        previous = terminator
        if keyword in ('if', 'elif', 'then', 'else', 'do', '!', 'while', 'until'):
            argv = argv[1:]
            pos = 0
            while pos < len(argv) and _ASSIGNMENT.match(argv[pos]):
                pos += 1
        inline = None
        for word in argv[:pos]:
            if word.startswith('PYTHONOPTIMIZE='):
                inline = word.partition('=')[2]
        if pos == len(argv):
            if inline is not None and terminator not in ('|', '|&', '&'):
                local = _DYNAMIC if conditional else inline
            continue
        command = argv[pos]
        if command in ('export', 'unset'):
            if terminator not in ('|', '|&', '&'):
                for word in argv[pos + 1:]:
                    name, equals, value = word.partition('=')
                    if name == 'PYTHONOPTIMIZE':
                        exported = conditional or (command == 'export' and '-n' not in argv[pos + 1:])
                        if conditional or command == 'unset' or equals:
                            local = _DYNAMIC if conditional else value
            continue
        value = inline if inline is not None else local if exported else ''
        if command == 'cd' and conditional:
            yield line, ['cd', _DYNAMIC], value
            continue
        while pos < len(argv) and argv[pos] in ('exec', 'command'):
            pos += 1
            if pos < len(argv) and argv[pos] == '--':
                pos += 1
        if pos < len(argv) and argv[pos].rsplit('/', 1)[-1] == 'env':
            pos, value = _environment(argv, pos, value)
        if pos < len(argv):
            yield line, argv[pos:], value


_PYTHON_EXE = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?\Z")
_ENV_INTEGER = re.compile(r"[ \t\n\r\v\f]*[+-]?([0-9]+)\Z")
_PLAIN_FLAGS = frozenset("bBdiqRsStuv")
_HELP_FLAGS = frozenset("h?V")
_HASH_PYCS_VALUES = frozenset(("always", "default", "never"))
_LONG_HELP = frozenset(("--help", "--help-all", "--help-env", "--help-xoptions", "--version"))


def _environment_optimized(value: str) -> bool:
    if not value:
        return False
    match = _ENV_INTEGER.fullmatch(value)
    if match is None:
        return True
    return bool(match.group(1).lstrip("0"))


def _reason(explicit: int, use_environment: bool, optimize: str) -> str:
    if explicit:
        return "-OO" if explicit > 1 else "-O"
    if use_environment and _DYNAMIC in optimize:
        return _UNKNOWN_ENV
    if use_environment and _environment_optimized(optimize):
        return "PYTHONOPTIMIZE"
    return ""


def _launch(argv: Sequence[str], optimize: str) -> tuple[str, str, str] | None:
    if not argv:
        return None
    executable = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    if _PYTHON_EXE.fullmatch(executable) is None:
        return None
    use_environment = True
    search_cwd = True
    skip_first_line = False
    explicit = 0
    index = 1
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            index += 1
            break
        if argument == "-" or not argument.startswith("-"):
            break
        if argument in _LONG_HELP:
            return None
        if argument == "--check-hash-based-pycs":
            if index + 1 >= len(argv) or argv[index + 1] not in _HASH_PYCS_VALUES:
                return None
            index += 2
            continue
        if argument.startswith("--"):
            return None
        cluster = argument[1:]
        position = 0
        while position < len(cluster):
            flag = cluster[position]
            if flag in "EIP":
                if flag in "EI":
                    use_environment = False
                if flag in "IP":
                    search_cwd = False
            elif flag == "O":
                explicit = min(2, explicit + 1)
            elif flag == "x":
                skip_first_line = True
            elif flag in "cm":
                if position + 1 < len(cluster):
                    target = cluster[position + 1:]
                elif index + 1 < len(argv):
                    target = argv[index + 1]
                else:
                    return None
                kind = "code" if flag == "c" else "module"
                if flag == "m" and not search_cwd:
                    kind = "external-module"
                return kind, target, _reason(explicit, use_environment, optimize)
            elif flag in "WX":
                if position + 1 == len(cluster):
                    if index + 1 >= len(argv):
                        return None
                    index += 1
                break
            elif flag in _HELP_FLAGS:
                return None
            elif flag not in _PLAIN_FLAGS:
                return None
            position += 1
        index += 1
    if index >= len(argv) or argv[index] == "-":
        return None
    kind = "script-skip-first" if skip_first_line else "script"
    return kind, argv[index], _reason(explicit, use_environment, optimize)


def _assert_lines(source: bytes, filename: str) -> list[int]:
    tree = ast.parse(source, filename=filename)
    return sorted({node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)})


MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 4096
MAX_LAUNCHES = 4096
TESTS = PurePosixPath('/tests')


@dataclass
class Audit:
    bytes_read: int = 0
    launches: int = 0
    findings: list[dict[str, Any]] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)

    def read(self, base: Path, path: Path) -> bytes:
        if path.resolve() != path or not path.is_relative_to(base) or not path.is_file():
            raise ValueError(f'not a regular task file: {path}')
        with path.open('rb') as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        self.bytes_read += len(data)
        if len(data) > MAX_FILE_BYTES or self.bytes_read > MAX_TOTAL_BYTES:
            raise ValueError(f'audit byte limit exceeded reading {path}')
        return data


def _tasks(root: Path) -> list[Path]:
    if (root / 'tests/test.sh').exists() or (root / 'task.toml').is_file():
        return [root]
    tasks: list[Path] = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_ENTRIES:
                raise ValueError('too many entries in the suite directory')
            if entry.is_dir(follow_symlinks=False):
                child = Path(entry.path)
                if (child / 'task.toml').is_file() or (child / 'tests/test.sh').is_file():
                    tasks.append(child)
    if not tasks:
        raise ValueError('expected a task with tests/test.sh or a directory containing such tasks')
    return sorted(tasks)


def _inherited(audit: Audit, task: Path, fallback: str | None) -> str | None:
    config = task / 'task.toml'
    if not config.exists():
        return fallback
    verifier = tomllib.loads(audit.read(task, config).decode()).get('verifier', {})
    env = verifier.get('env', {}) if isinstance(verifier, dict) else None
    value = env.get('PYTHONOPTIMIZE', fallback) if isinstance(env, dict) else None
    if not isinstance(env, dict) or (value is not None and not isinstance(value, str)):
        raise ValueError(f'{config}: expected verifier.env with string PYTHONOPTIMIZE')
    return value


def _container_path(cwd: PurePosixPath | None, word: str) -> PurePosixPath | None:
    if not word or _DYNAMIC in word:
        return None
    path = PurePosixPath(word)
    if not path.is_absolute():
        if cwd is None:
            return None
        path = cwd / path
    return PurePosixPath(posixpath.normpath(str(path)))


def _source(task: Path, cwd: PurePosixPath | None, kind: str, target: str) -> Path | None:
    if kind == 'external-module':
        return None
    if kind == 'module':
        parts = target.split('.')
        if not all(part.isidentifier() for part in parts):
            return None
        target = '/'.join(parts)
    location = _container_path(cwd, target)
    if location is None or not location.is_relative_to(TESTS):
        return None
    path = task / 'tests' / location.relative_to(TESTS)
    if kind == 'module':
        path = path / '__main__.py' if (path / '__init__.py').is_file() else path.with_suffix('.py')
    return path if path.is_file() else None


def _record(audit: Audit, root: Path, task: Path, cwd: PurePosixPath | None,
            launcher: str, line: int, launch: tuple[str, str, str]) -> None:
    kind, target, reason = launch
    audit.launches += 1
    if audit.launches > MAX_LAUNCHES:
        raise ValueError('too many direct Python launches')
    if not reason:
        return
    if reason == _UNKNOWN_ENV or _DYNAMIC in target:
        name = '-c' if kind == 'code' else target.replace(_DYNAMIC, '<expansion>')
        audit.unresolved.append(dict(launcher=launcher, line=line, target=name, reason=reason))
        return
    if kind == 'code':
        label, data = f'{launcher}:{line} (-c)', target.encode()
    else:
        path = _source(task, cwd, kind, target)
        if path is None:
            audit.unresolved.append(dict(launcher=launcher, line=line, target=target, reason=reason))
            return
        label, data = path.relative_to(root).as_posix(), audit.read(task / 'tests', path)
        if kind == 'script-skip-first':
            data = b'\n' + data.partition(b'\n')[2]
    lines = _assert_lines(data, label)
    if lines:
        audit.findings.append(dict(launcher=launcher, line=line, source=label, assert_lines=lines, reason=reason))


def _audit(root: Path, optimize: str | None, start: str) -> dict[str, Any]:
    root = root.resolve(strict=True)
    tasks = _tasks(root)
    initial = _container_path(None, start)
    if initial is None:
        raise ValueError('--cwd must be a literal absolute container path')
    audit = Audit()
    for task in tasks:
        entry = task / 'tests/test.sh'
        launcher = entry.relative_to(root).as_posix()
        cwd: PurePosixPath | None = initial
        shell = audit.read(task, entry).decode()
        for line, words, env in _shell_commands(shell, _inherited(audit, task, optimize)):
            if words[:1] == ['cd']:
                cwd = _container_path(cwd, words[-1]) if len(words) >= 2 else None
                continue
            launch = _launch(words, env)
            if launch is not None:
                _record(audit, root, task, cwd, launcher, line, launch)
    return dict(schema=1, ok=not (audit.findings or audit.unresolved), task_count=len(tasks),
                launches_checked=audit.launches, findings=audit.findings, unresolved=audit.unresolved)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m repo_suites.verifier_assert_mode',
        description='Find assert statements removed by direct Python launches in tests/test.sh.',
        epilog='Static scan of literal commands, not a shell interpreter. Does not follow imports or test discovery.')
    parser.add_argument('--root', '--suite-dir', type=Path, default=Path('.'),
                        help='task directory or directory of tasks (default: current directory)')
    parser.add_argument('--cwd', default='/tests', help='starting container working directory (default: /tests)')
    parser.add_argument('--pythonoptimize', metavar='VALUE',
                        help='modeled inherited PYTHONOPTIMIZE, before task and shell overrides (default: unset)')
    parser.add_argument('--json', action='store_true', help='emit canonical JSON instead of text')
    parser.add_argument('--strict', action='store_true', help='exit 1 for stripped asserts or unresolved optimized targets')
    parser.add_argument('--out', type=Path, help='also write the report to this path')
    return parser


def _text(report: dict[str, Any]) -> str:
    lines = [f"Direct Python launches: {report['launches_checked']}; affected: {len(report['findings'])}; "
             f"unresolved: {len(report['unresolved'])}"]
    for row in report['findings']:
        numbers = ', '.join(map(str, row['assert_lines']))
        lines.append(f"{row['launcher']}:{row['line']}: {row['reason']} strips asserts in {row['source']} at lines {numbers}")
    for row in report['unresolved']:
        lines.append(f"{row['launcher']}:{row['line']}: unresolved launch: {row['target']!r} ({row['reason']})")
    return '\n'.join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _audit(args.root, args.pythonoptimize, args.cwd)
        text = (canon(report) if args.json else _text(report)) + '\n'
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding='utf-8')
    except (OSError, ValueError, SyntaxError, RecursionError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report['ok'])


def _dst_shell(task: Path, launcher: Path) -> None:
    (task / 'task.toml').write_text('[verifier.env]\nPYTHONOPTIMIZE = "2"\n', encoding='utf-8')
    (task / 'tests/log.py').write_text('print("assert True")\n', encoding='utf-8')
    (task / 'tests/header.py').write_text('assert False\nassert True\n', encoding='utf-8')
    launcher.write_text('\n'.join((
        'python3 check.py',
        'unset PYTHONOPTIMIZE',
        'python3 check.py',
        'PYTHONOPTIMIZE=enabled python3 check.py',
        'python3 check.py',
        'export PYTHONOPTIMIZE=1',
        'env -u PYTHONOPTIMIZE python3 check.py',
        'env PYTHONOPTIMIZE=2 python3 -EI check.py',
        'python3 -WIgnored -X utf8 -IOO check.py',
        "cat <<'EXAMPLE'",
        'python3 -O check.py',
        'EXAMPLE',
        'python3 -OO ' + chr(92),
        '    check.py',
        'python3 -I -c "assert False"',
        'python3 -O -c "assert False"',
        'cd /outside',
        'python3 -O check.py',
        'python3 -OO /tests/log.py',
        'cd /tests',
        'python3 -Ox header.py',
        'exec /usr/bin/python3.12 -Om check',
    )), encoding='utf-8')
    report = _audit(task, '', '/tests')
    assert [row['line'] for row in report['findings']] == [1, 4, 9, 13, 16, 21, 22]
    assert report['findings'][-3]['assert_lines'] == [1]
    assert report['findings'][-2]['assert_lines'] == [2]
    assert report['findings'][-1]['assert_lines'] == [6, 9]
    assert [row['line'] for row in report['unresolved']] == [18]
    assert not report['ok']


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _fixture(root: Path) -> tuple[Path, Path]:
    tests = root / "task" / "tests"
    tests.mkdir(parents=True)
    launcher = tests / "test.sh"
    launcher.write_text("\n:\npython3 /tests/check.py\n", encoding="utf-8")
    (tests / "check.py").write_text(
        'TEXT = """\nassert text\n"""\ndef check():\n    if True:\n        assert (\n            1\n        )\nassert False\n',
        encoding="utf-8",
    )
    return root / "task", launcher


def _risky(argv: Sequence[str]) -> tuple[str, dict[str, Any]]:
    code, output, errors = _capture((*argv, "--json", "--strict"))
    assert code == 1 and not errors
    report = json.loads(output)
    assert not report["ok"] and len(report["findings"]) == 1
    finding = report["findings"][0]
    assert finding["launcher"] == "tests/test.sh" and finding["line"] == 3
    assert finding["source"] == "tests/check.py" and finding["assert_lines"] == [6, 9]
    return output, report


def _dst_launch_modes(task: Path, launcher: Path) -> None:
    argv = ("--root", str(task), "--pythonoptimize", "2")
    output, _ = _risky(argv)
    assert _capture((*argv, "--json")) == (0, output, "")
    for flag in ("-E", "-I"):
        launcher.write_text(f"\n:\npython3 {flag} /tests/check.py\n", encoding="utf-8")
        code, clean, errors = _capture((*argv, "--json", "--strict"))
        assert code == 0 and not errors
        clean_report = json.loads(clean)
        assert clean_report["ok"] and not clean_report["findings"]
    launcher.write_text("\n:\npython3 -E -O /tests/check.py\n", encoding="utf-8")
    _risky(("--root", str(task), "--pythonoptimize", "0"))
    launcher.write_text("\n:\npython3 /tests/check.py -O\n", encoding="utf-8")
    code, clean, errors = _capture(("--root", str(task), "--pythonoptimize", "0", "--json", "--strict"))
    assert code == 0 and not errors and json.loads(clean)["ok"]


def _dst_syntax_fault(task: Path, launcher: Path) -> None:
    launcher.write_text("\n:\npython3 -O /tests/check.py\n", encoding="utf-8")
    (task / "tests" / "check.py").write_text("def broken(:\n", encoding="utf-8")
    code, output, errors = _capture(("--root", str(task), "--json", "--strict"))
    assert code == 2 and not output and "error:" in errors


def _dst_cli(root: Path, task: Path, launcher: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--pythonoptimize" in output and not errors
    code, clean, errors = _capture(("--root", str(task), "--json", "--strict"))
    assert code == 0 and not errors and json.loads(clean)["ok"]
    launcher.write_text("\n:\npython3 -O /tests/check.py\n", encoding="utf-8")
    argv = ("--root", str(task))
    risky, _ = _risky(argv)
    code, text, errors = _capture((*argv, "--strict"))
    assert code == 1 and not errors
    assert "tests/test.sh" in text and "tests/check.py" in text
    target = root / "reports" / "audit.json"
    assert _capture((*argv, "--strict", "--json", "--out", str(target))) == (1, risky, "")
    assert target.read_text(encoding="utf-8") == risky


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        task, launcher = _fixture(fixture)
        _dst_cli(fixture, task, launcher)
        launcher.write_text("\n:\npython3 /tests/check.py\n", encoding="utf-8")
        _dst_launch_modes(task, launcher)
        _dst_shell(task, launcher)
        _dst_syntax_fault(task, launcher)


if __name__ == "__main__":
    raise SystemExit(main())
