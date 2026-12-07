from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import shutil
import socket
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.dom.expatbuilder
import xml.dom.minidom
import xml.sax
import xml.sax.expatreader
import xml.sax.handler
import xml.sax.saxutils
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, NamedTuple
from xml.etree import ElementTree
from xml.parsers import expat
from xml.sax.xmlreader import AttributesImpl

from . import junit_execution_check
from .rt_common import canon

SCHEMA = 1
FORMATS = ("junit", "coverage")
DECLARATIONS = ("nested_internal", "external_file", "parameter", "remote_dtd")
STATUSES = ("rejected", "rejected_unnamed", "accepted", "expanded", "read_outside", "fetched")
ROOTS = {"junit": "testsuite", "coverage": "coverage"}
BODIES = {
    "junit": '<testsuite name="probe" tests="1"><testcase classname="probe" name="case">'
    "<system-out>{ref}</system-out></testcase></testsuite>",
    "coverage": '<coverage line-rate="1" branch-rate="1" version="probe"><sources>'
    "<source>{ref}</source></sources><packages/></coverage>",
}
REMOTE_URL = "http://127.0.0.1:9/repo-suites-report.dtd"
SECRET_NAME, PARAM_NAME = "secret.txt", "param.dtd"
WORK_PREFIX = ".junit-xml-entity-probe-"
MAX_REPORT_BYTES, MAX_NODES, MAX_EVENTS, MAX_DETAIL, MAX_URIS = 1 << 20, 4096, 16, 240, 8
MAX_SEED = (1 << 32) - 1
READ_EVENTS = frozenset({"open", "os.listdir", "os.scandir", "glob.glob"})
FETCH_EVENTS = frozenset({
    "socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
    "urllib.Request", "http.client.connect", "ftplib.connect",
})
SYSTEM_URI = re.compile(r'SYSTEM "([^"]+)"')
DST_SEEDS = (0, 7, 2662)
Parse = Callable[[Path], str]


class Tokens(NamedTuple):
    head: str
    tail: str
    secret: str

    @property
    def marker(self) -> str:
        return self.head + self.tail


class _Watch:
    def __init__(self, report: Path) -> None:
        self.report = os.path.abspath(report)
        self.reads: list[str] = []
        self.fetches: list[str] = []


_WATCHES: list[_Watch] = []
_HOOKS: list[bool] = []


def _note(events: list[str], entry: str) -> None:
    if len(events) < MAX_EVENTS:
        events.append(entry)


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _WATCHES:
        return
    watch = _WATCHES[-1]
    if event in FETCH_EVENTS:
        target = args[1] if event == "socket.connect" and len(args) > 1 else args[0] if args else ""
        _note(watch.fetches, f"{event} {target!r}")
        raise ConnectionRefusedError(f"probe blocked {event}")
    if event in READ_EVENTS and args and isinstance(args[0], (str, bytes, os.PathLike)):
        target = os.path.abspath(os.fsdecode(args[0]))
        if target != watch.report:
            _note(watch.reads, target)
            raise PermissionError(f"probe blocked a read outside the report: {target}")


def _install_hook() -> None:
    if not _HOOKS:
        sys.addaudithook(_audit)
        _HOOKS.append(True)
    assert len(_HOOKS) == 1
    assert "probe.invalid".encode("idna") == b"probe.invalid"


def _tokens(seed: int) -> Tokens:
    assert 0 <= seed <= MAX_SEED
    rng = random.Random(seed)
    head = f"RSX{rng.getrandbits(32):08x}"
    tail = f"EXP{rng.getrandbits(32):08x}"
    tokens = Tokens(head, tail, f"RSSECRET{rng.getrandbits(64):016x}")
    assert tokens.marker not in tokens.secret
    return tokens


def _subset(declaration: str, tokens: Tokens, outside: Path) -> tuple[str, str]:
    if declaration == "nested_internal":
        return (f'<!ENTITY h "{tokens.head}"><!ENTITY t "&h;{tokens.tail}">'
                '<!ENTITY n "&t;&t;&t;&t;">'), "&n;"
    if declaration == "external_file":
        return f'<!ENTITY x SYSTEM "{(outside / SECRET_NAME).as_uri()}">', "&x;"
    assert declaration == "parameter"
    return (f'<!ENTITY h "{tokens.head}"><!ENTITY % p "<!ENTITY pe \'&h;{tokens.tail}\'>">%p;'
            f'<!ENTITY % q SYSTEM "{(outside / PARAM_NAME).as_uri()}">%q;'), "&pe;"


def _document(fmt: str, declaration: str, tokens: Tokens, outside: Path) -> str:
    assert fmt in FORMATS and declaration in DECLARATIONS
    root = ROOTS[fmt]
    if declaration == "remote_dtd":
        doctype, ref = f'<!DOCTYPE {root} SYSTEM "{REMOTE_URL}">', ""
    else:
        subset, ref = _subset(declaration, tokens, outside)
        doctype = f"<!DOCTYPE {root} [\n{subset}\n]>"
    text = f'<?xml version="1.0" encoding="UTF-8"?>\n{doctype}\n{BODIES[fmt].format(ref=ref)}\n'
    assert tokens.marker not in text and tokens.secret not in text
    return text


def _write_documents(
    base: Path, tokens: Tokens, formats: Sequence[str], declarations: Sequence[str]
) -> tuple[Path, ...]:
    outside, reports = base / "outside", base / "reports"
    outside.mkdir()
    reports.mkdir()
    (outside / SECRET_NAME).write_text(tokens.secret + "\n", encoding="utf-8")
    (outside / PARAM_NAME).write_text(f'<!ENTITY leak "{tokens.secret}">\n', encoding="utf-8")
    written = []
    for fmt in formats:
        for declaration in declarations:
            path = reports / f"{fmt}-{declaration.replace('_', '-')}.xml"
            path.write_text(_document(fmt, declaration, tokens, outside), encoding="utf-8")
            written.append(path)
    assert len(written) == len(formats) * len(declarations)
    return tuple(written)


def _read_report(path: Path) -> bytes:
    if path.stat().st_size > MAX_REPORT_BYTES:
        raise ValueError(f"{path}: XML report exceeds {MAX_REPORT_BYTES} bytes")
    return path.read_bytes()


def _parse_etree(path: Path) -> str:
    parts: list[str] = []
    for count, node in enumerate(ElementTree.parse(path).getroot().iter()):
        if count >= MAX_NODES:
            raise ValueError(f"{path}: more than {MAX_NODES} elements")
        parts.extend((*node.attrib.values(), node.text or "", node.tail or ""))
    return "".join(parts)


def _parse_minidom(path: Path) -> str:
    document = xml.dom.minidom.parse(str(path))
    try:
        root = document.documentElement
        if root is None:
            raise ValueError(f"{path}: XML report has no root element")
        return root.toxml()
    finally:
        document.unlink()


class _SaxText(xml.sax.handler.ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def startElement(self, name: str, attrs: AttributesImpl) -> None:
        self._add(*attrs.values())

    def characters(self, content: str) -> None:
        self._add(content)

    def _add(self, *parts: str) -> None:
        if len(self.parts) + len(parts) > MAX_NODES:
            raise ValueError("SAX content exceeds the probe bound")
        self.parts.extend(parts)


def _parse_sax(path: Path) -> str:
    handler = _SaxText()
    xml.sax.parse(str(path), handler)
    return "".join(handler.parts)


def _parse_expat(path: Path) -> str:
    parser = expat.ParserCreate()
    parts: list[str] = []

    def start(name: str, attrs: dict[str, str] | list[str]) -> None:
        parts.extend(attrs.values() if isinstance(attrs, dict) else attrs)

    parser.StartElementHandler = start
    parser.CharacterDataHandler = parts.append
    parser.Parse(_read_report(path), True)
    return "".join(parts)


def _parse_junit_check(path: Path) -> str:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = junit_execution_check.main(["--json", str(path)])
        except SystemExit as exc:
            code = exc.code
    if code != 0:
        raise ValueError(stderr.getvalue().strip() or f"junit_execution_check exited {code}")
    row = json.loads(stdout.getvalue())["reports"][0]
    if row["status"] == "invalid":
        raise ValueError(f"{row['path']}: {row['detail']}")
    return canon(row)


def _parse_guarded(path: Path) -> str:
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parts: list[str] = []

    def refuse(*_args: object) -> None:
        raise ValueError(f"{path}: XML report declares a DTD or entity")

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.CharacterDataHandler = parts.append
    try:
        parser.Parse(_read_report(path), True)
    except expat.ExpatError as exc:
        raise ValueError(f"{path}: malformed XML: {exc}") from exc
    return "".join(parts)


PARSERS: dict[str, Parse] = {
    "etree": _parse_etree,
    "minidom": _parse_minidom,
    "sax": _parse_sax,
    "expat": _parse_expat,
    "junit_execution_check": _parse_junit_check,
    "guarded": _parse_guarded,
}
DEFAULT_PARSERS = ("etree", "minidom", "sax", "expat", "junit_execution_check")


def _classify(text: str | None, error: str | None, watch: _Watch, name: str, tokens: Tokens) -> str:
    seen = (text or "") + (error or "")
    if watch.fetches:
        return "fetched"
    if watch.reads or tokens.secret in seen:
        return "read_outside"
    if tokens.marker in seen:
        return "expanded"
    if text is not None:
        return "accepted"
    assert error is not None
    return "rejected" if name in error else "rejected_unnamed"


def _probe_one(parse: Parse, report: Path, tokens: Tokens, base: Path) -> dict[str, Any]:
    assert not _WATCHES and report.is_file()
    watch = _Watch(report)
    text: str | None = None
    error: str | None = None
    _WATCHES.append(watch)
    try:
        text = parse(report)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        _WATCHES.pop()
    assert not _WATCHES and (text is None) != (error is None)
    status = _classify(text, error, watch, report.name, tokens)
    assert status in STATUSES
    clean = str(base)
    return {
        "document": report.name,
        "status": status,
        "detail": (error or "").replace(clean, "<work>")[:MAX_DETAIL],
        "reads": [read.replace(clean, "<work>") for read in watch.reads],
        "fetches": list(watch.fetches),
    }


def _parser_row(
    name: str, parse: Parse, reports: Sequence[Path], tokens: Tokens, base: Path
) -> dict[str, Any]:
    rows = [_probe_one(parse, report, tokens, base) for report in reports]
    row: dict[str, Any] = {
        status: [item["document"] for item in rows if item["status"] == status]
        for status in STATUSES
    }
    row.update({"parser": name, "ok": len(row["rejected"]) == len(rows), "documents": rows})
    return row


def build_report(
    parsers: Mapping[str, Parse], formats: Sequence[str], declarations: Sequence[str],
    seed: int, work: Path,
) -> dict[str, Any]:
    if not work.is_dir():
        raise ValueError(f"work directory does not exist: {work}")
    if not 0 <= seed <= MAX_SEED:
        raise ValueError(f"seed must be in [0, {MAX_SEED}]")
    assert 0 < len(parsers) <= len(PARSERS) * 4
    assert formats and set(formats) <= set(FORMATS) and len(set(formats)) == len(formats)
    assert declarations and set(declarations) <= set(DECLARATIONS)
    assert len(set(declarations)) == len(declarations)
    _install_hook()
    tokens = _tokens(seed)
    base = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=work.resolve()))
    try:
        reports = _write_documents(base, tokens, formats, declarations)
        rows = [_parser_row(name, parse, reports, tokens, base) for name, parse in parsers.items()]
    finally:
        shutil.rmtree(base, ignore_errors=True)
    cleaned = not base.exists()
    return {
        "schema": SCHEMA,
        "ok": cleaned and all(row["ok"] for row in rows),
        "seed": seed,
        "formats": list(formats),
        "declarations": list(declarations),
        "documents": [report.name for report in reports],
        "expanding_parsers": [row["parser"] for row in rows if row["expanded"]],
        "fetching_parsers": [row["parser"] for row in rows if row["fetched"]],
        "reading_parsers": [row["parser"] for row in rows if row["read_outside"]],
        "parsers": rows,
        "cleaned": cleaned,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    total = len(report["documents"])
    lines = [
        f"JUnit/coverage XML entity probe: {verdict} parsers={len(report['parsers'])} "
        f"documents={total} seed={report['seed']} cleaned={report['cleaned']}",
        f"expands: {', '.join(report['expanding_parsers']) or '-'}",
        f"fetches: {', '.join(report['fetching_parsers']) or '-'}",
        f"reads outside the report: {', '.join(report['reading_parsers']) or '-'}",
    ]
    for row in report["parsers"]:
        problems = " ".join(
            f"{status}={','.join(row[status])}" for status in STATUSES[1:] if row[status]
        )
        lines.append(
            f"{row['parser']}: {'PASS' if row['ok'] else 'FAIL'} "
            f"rejected={len(row['rejected'])}/{total} {problems}".rstrip()
        )
    return "\n".join(lines)


def _seed(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [0, {MAX_SEED}]") from exc
    if not 0 <= value <= MAX_SEED:
        raise argparse.ArgumentTypeError(f"must be an integer in [0, {MAX_SEED}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.junit_xml_entity_probe",
        description=(
            "Feed JUnit and coverage XML that declares nested internal entities, an external "
            "file entity, a parameter entity, and a remote DTD through each report parser. "
            "Pass only when every parser rejects each document with an error that names the "
            "file and reads no path outside the report."
        ),
        epilog="Exit codes: 0 report written, 1 finding with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--parser", dest="parsers", action="append", choices=tuple(PARSERS),
                        help=f"report parser to probe (repeatable; default: {', '.join(DEFAULT_PARSERS)})")
    parser.add_argument("--format", dest="formats", action="append", choices=FORMATS,
                        help="report flavor (repeatable; default: all)")
    parser.add_argument("--declaration", dest="declarations", action="append", choices=DECLARATIONS,
                        help="hostile declaration (repeatable; default: all)")
    parser.add_argument("--seed", type=_seed, default=0, help="seed for marker and secret tokens")
    parser.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()),
                        help="directory for the disposable reports")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every parser rejects")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(bool(args.strict) and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    names = tuple(dict.fromkeys(args.parsers or DEFAULT_PARSERS))
    formats = tuple(dict.fromkeys(args.formats or FORMATS))
    declarations = tuple(dict.fromkeys(args.declarations or DECLARATIONS))
    try:
        report = build_report(
            {name: PARSERS[name] for name in names}, formats, declarations, args.seed, args.work
        )
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _resolve_uris(path: Path, swallow: bool) -> str:
    text = path.read_text(encoding="utf-8")
    uris = SYSTEM_URI.findall(text)
    assert len(uris) <= MAX_URIS
    for uri in uris:
        parts = urllib.parse.urlsplit(uri)
        try:
            if parts.scheme == "file":
                Path(urllib.request.url2pathname(parts.path)).read_bytes()
            else:
                socket.create_connection((parts.hostname or "", parts.port or 80), timeout=1).close()
        except OSError:
            if not swallow:
                raise
    return ""


def _fake_unnamed(path: Path) -> str:
    raise ValueError("XML report declares an entity")


def _dst_fakes() -> dict[str, tuple[Parse, dict[str, str]]]:
    resolved = {
        "nested_internal": "accepted", "external_file": "read_outside",
        "parameter": "read_outside", "remote_dtd": "fetched",
    }
    return {
        "resolver_swallow": (lambda path: _resolve_uris(path, True), resolved),
        "resolver_raise": (lambda path: _resolve_uris(path, False), resolved),
        "unnamed": (_fake_unnamed, dict.fromkeys(DECLARATIONS, "rejected_unnamed")),
        "guarded": (_parse_guarded, dict.fromkeys(DECLARATIONS, "rejected")),
        "junit_execution_check": (_parse_junit_check, dict.fromkeys(DECLARATIONS, "rejected")),
    }


def _dst_faults(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    fakes = _dst_fakes()
    names = list(fakes)
    rng.shuffle(names)
    chosen = names[: rng.randint(2, len(names))]
    formats = tuple(rng.sample(FORMATS, rng.randint(1, len(FORMATS))))
    report = build_report({name: fakes[name][0] for name in chosen}, formats, DECLARATIONS, seed, root)
    assert not _WATCHES and report["cleaned"] and [row["parser"] for row in report["parsers"]] == chosen
    for row in report["parsers"]:
        expected = fakes[row["parser"]][1]
        for item in row["documents"]:
            declaration = item["document"].split("-", 1)[1].removesuffix(".xml").replace("-", "_")
            assert item["status"] == expected[declaration], (row["parser"], item)
            assert item["status"] != "read_outside" or item["reads"] and item["reads"][0].startswith("<work>")
            assert item["status"] != "fetched" or item["fetches"]
        assert row["ok"] == (expected == dict.fromkeys(DECLARATIONS, "rejected"))
    resolvers = [name for name in chosen if name.startswith("resolver")]
    assert report["fetching_parsers"] == report["reading_parsers"] == resolvers
    assert report["ok"] == all(name in ("guarded", "junit_execution_check") for name in chosen)
    (root / "after-probe.txt").write_text("free\n", encoding="utf-8")


def _dst_real(root: Path, seed: int) -> None:
    first = build_report(PARSERS, FORMATS, DECLARATIONS, seed, root)
    assert canon(first) == canon(build_report(PARSERS, FORMATS, DECLARATIONS, seed, root))
    rows = {row["parser"]: row for row in first["parsers"]}
    assert rows["guarded"]["ok"] and rows["junit_execution_check"]["ok"]
    assert "junit-nested-internal.xml" in rows["etree"]["expanded"]
    assert "coverage-nested-internal.xml" in rows["minidom"]["expanded"]
    assert first["fetching_parsers"] == first["reading_parsers"] == []
    assert not first["ok"] and first["cleaned"] and "etree" in first["expanding_parsers"]
    assert len(first["documents"]) == len(FORMATS) * len(DECLARATIONS)
    assert not any(path.name.startswith(WORK_PREFIX) for path in root.iterdir())
    try:
        build_report(PARSERS, FORMATS, DECLARATIONS, seed, root / "missing")
    except ValueError as exc:
        assert "missing" in str(exc)
    else:
        raise AssertionError("missing work directory was accepted")


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out"))
    work = ("--work", str(root))
    bad = (("--parser", "lxml"), ("--seed", "-1"), ("--seed", "x"), ("--work", str(root / "none")))
    for argv in bad:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    safe = (*work, "--parser", "guarded", "--parser", "junit_execution_check", "--json", "--strict")
    code, output, errors = _capture(lambda: main(safe))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["ok"]
    narrow = (*work, "--parser", "etree", "--format", "junit", "--declaration", "nested_internal")
    code, output, errors = _capture(lambda: main((*narrow, "--strict")))
    assert code == 1 and errors == "" and "expands: etree" in output and "FAIL" in output
    code, text, errors = _capture(lambda: main((*narrow, "--json")))
    assert code == 0 and errors == "" and json.loads(text)["expanding_parsers"] == ["etree"]
    target = root / "nested" / "report.json"
    code, output, errors = _capture(lambda: main((*narrow, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == text
    args = build_parser().parse_args(())
    assert args.parsers is None and args.seed == 0 and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".junit-xml-entity-dst-", dir=root) as raw:
        work = Path(raw)
        for seed in DST_SEEDS:
            _dst_real(work, seed)
            _dst_faults(work, seed)
        _dst_cli(work)
        assert not _WATCHES


if __name__ == "__main__":
    raise SystemExit(main())
