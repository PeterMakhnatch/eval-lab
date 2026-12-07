from __future__ import annotations

import argparse
import codecs
import hashlib
import json
import random
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_STREAM_BYTES = 1 << 16
DEFAULT_MAX_BYTES = 1 << 14
MAX_REPORTED = 16
MAX_RETRY_DIGITS = 18
BUILTIN_SOURCE = "builtin"
MULTIBYTE = "multibyte_character"
CRLF = "crlf_pair"
MULTILINE = "multiline_data"
OTHER = "other"
REQUIRED_CLASSES = (MULTIBYTE, CRLF, MULTILINE)
FAULT_NONE = "none"
FAULT_DECODE = "chunk-decode"
FAULT_NEWLINE = "chunk-newline"
FAULT_DISPATCH = "chunk-dispatch"
FAULT_CLASSES = {FAULT_DECODE: MULTIBYTE, FAULT_NEWLINE: CRLF, FAULT_DISPATCH: MULTILINE}
FAULTS = (FAULT_NONE, *FAULT_CLASSES)
_BOM = b"\xef\xbb\xbf"
_LINE = re.compile(rb"([^\r\n]*)(?:\r\n|\n|\r)")
FIXTURE = (
    "\ufeffretry: 3000\r\n"
    ": OPENROUTER PROCESSING\r\n\r\n"
    'event: message_start\r\nid: evt-1\r\ndata: {"type":"message_start"}\r\n\r\n'
    'event: content_block_delta\r\nid: evt-2\r\ndata: {"delta":\r\n'
    'data:  "caf\u00e9 \u65e5\u672c \U0001f600"}\r\n\r\n'
    "event: ping\n\n"
    'data:{"delta":"na\u00efve"}\n\n'
    "id: evt-\u00e9\rdata: line one\rdata\rdata: line three \u20ac\r\r"
    "id: bad\x00id\nretry: 12x\nunknown: field\ndata: [DONE]\n\n"
    "data: [trunc"
).encode("utf-8")


class Event(NamedTuple):
    type: str
    data: str
    last_event_id: str
    retry: int | None


class Parsed(NamedTuple):
    events: tuple[Event, ...]
    last_event_id: str
    retry: int | None


class _Decoder:
    def __init__(self, fault: str) -> None:
        assert fault in FAULTS, fault
        self.fault = fault
        self.utf8 = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.started = False
        self.after_cr = False
        self.partial = ""
        self.event_type = ""
        self.data: list[str] = []
        self.last_event_id = ""
        self.retry: int | None = None
        self.events: list[Event] = []

    def feed(self, chunk: bytes) -> None:
        assert len(chunk) <= MAX_STREAM_BYTES
        if self.fault == FAULT_DECODE:
            text = chunk.decode("utf-8", "replace")
        else:
            text = self.utf8.decode(chunk)
        if text and not self.started:
            self.started = True
            text = text.removeprefix("\ufeff")
        if text and self.after_cr:
            self.after_cr = False
            if text[0] == "\n" and self.fault != FAULT_NEWLINE:
                text = text[1:]
        self.after_cr = self.after_cr or text.endswith("\r")
        lines = (self.partial + text.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
        self.partial = lines.pop()
        for line in lines:
            self._line(line)
        if self.fault == FAULT_DISPATCH and self.data:
            self._dispatch()

    def _line(self, line: str) -> None:
        if not line:
            self._dispatch()
            return
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            self.event_type = value
        elif name == "data":
            self.data.append(value)
        elif name == "id" and "\x00" not in value:
            self.last_event_id = value
        elif name == "retry" and value.isascii() and value.isdigit() and len(value) <= MAX_RETRY_DIGITS:
            self.retry = int(value)

    def _dispatch(self) -> None:
        assert len(self.events) < MAX_STREAM_BYTES
        if self.data:
            self.events.append(
                Event(self.event_type or "message", "\n".join(self.data), self.last_event_id, self.retry)
            )
        self.event_type = ""
        self.data = []


def _replay(chunks: Iterable[bytes], fault: str) -> Parsed:
    decoder = _Decoder(fault)
    for chunk in chunks:
        decoder.feed(chunk)
    return Parsed(tuple(decoder.events), decoder.last_event_id, decoder.retry)


def _multiline_spans(stream: bytes) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    first, last, count = 0, 0, 0
    for match in _LINE.finditer(stream, len(_BOM) if stream.startswith(_BOM) else 0):
        line = match.group(1)
        if not line:
            if count >= 2:
                spans.append((first, last))
            count = 0
        elif line == b"data" or line.startswith(b"data:"):
            first = first if count else match.start()
            last = match.end()
            count += 1
    assert all(0 <= start < end <= len(stream) for start, end in spans)
    return spans


def _classify(stream: bytes, spans: Sequence[tuple[int, int]]) -> list[tuple[str, ...]]:
    size = len(stream)
    inside = bytearray(size + 1)
    for start, end in spans:
        inside[start + 1 : end] = b"\x01" * (end - start - 1)
    classes: list[tuple[str, ...]] = []
    for offset in range(size + 1):
        found: list[str] = []
        if 0 < offset < size:
            if stream[offset] & 0xC0 == 0x80:
                found.append(MULTIBYTE)
            if stream[offset - 1] == 0x0D and stream[offset] == 0x0A:
                found.append(CRLF)
            if inside[offset]:
                found.append(MULTILINE)
        classes.append(tuple(found) or (OTHER,))
    assert len(classes) == size + 1
    return classes


def _first_difference(expected: Parsed, actual: Parsed) -> int:
    for index, (left, right) in enumerate(zip(expected.events, actual.events, strict=False)):
        if left != right:
            return index
    return min(len(expected.events), len(actual.events))


def _scan(
    stream: bytes, fault: str, expected: Parsed, classes: Sequence[tuple[str, ...]]
) -> list[dict[str, Any]]:
    assert len(classes) == len(stream) + 1
    mismatches: list[dict[str, Any]] = []
    for offset, names in enumerate(classes):
        actual = _replay((stream[:offset], stream[offset:]), fault)
        if actual != expected:
            mismatches.append({
                "offset": offset,
                "classes": list(names),
                "first_difference": _first_difference(expected, actual),
                "events": len(actual.events),
            })
    return mismatches


def _validate(stream: bytes, max_bytes: int) -> None:
    assert 0 < max_bytes <= MAX_STREAM_BYTES
    if not stream:
        raise ValueError("stream is empty")
    if len(stream) > max_bytes:
        raise ValueError(f"stream exceeds {max_bytes} bytes")
    try:
        stream.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"stream is not valid UTF-8 at byte {exc.start}") from exc


def build_report(
    stream: bytes,
    source: str = BUILTIN_SOURCE,
    fault: str = FAULT_NONE,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    assert fault in FAULTS and source
    _validate(stream, max_bytes)
    expected = _replay((stream,), FAULT_NONE)
    spans = _multiline_spans(stream)
    assert len(spans) == sum("\n" in event.data for event in expected.events)
    classes = _classify(stream, spans)
    mismatches = _scan(stream, fault, expected, classes)
    bytewise = _replay((stream[index : index + 1] for index in range(len(stream))), fault)
    tallies = {name: {"splits": 0, "mismatched": 0} for name in (*REQUIRED_CLASSES, OTHER)}
    for names in classes:
        for name in names:
            tallies[name]["splits"] += 1
    for row in mismatches:
        for name in row["classes"]:
            tallies[name]["mismatched"] += 1
    uncovered = [name for name in REQUIRED_CLASSES if not tallies[name]["splits"]]
    return {
        "schema": SCHEMA,
        "ok": not mismatches and bytewise == expected and not uncovered,
        "source": source,
        "fault": fault,
        "stream_bytes": len(stream),
        "stream_sha256": hashlib.sha256(stream).hexdigest(),
        "events": len(expected.events),
        "events_sha256": sha256_text(canon(expected)),
        "splits": len(classes),
        "mismatched_splits": len(mismatches),
        "bytewise_identical": bytewise == expected,
        "classes": tallies,
        "uncovered": uncovered,
        "mismatches": mismatches[:MAX_REPORTED],
        "mismatches_omitted": max(0, len(mismatches) - MAX_REPORTED),
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"SSE chunk boundary replay: {'PASS' if report['ok'] else 'FAIL'}",
        f"source={report['source']} fault={report['fault']} stream_bytes={report['stream_bytes']} "
        f"events={report['events']} splits={report['splits']} "
        f"mismatched_splits={report['mismatched_splits']} "
        f"bytewise_identical={report['bytewise_identical']}",
    ]
    for name, row in report["classes"].items():
        lines.append(f"{name}: splits={row['splits']} mismatched={row['mismatched']}")
    lines.append("uncovered=" + (",".join(report["uncovered"]) or "none"))
    for row in report["mismatches"]:
        lines.append(
            f"mismatch offset={row['offset']} classes={','.join(row['classes'])} "
            f"first_difference={row['first_difference']} events={row['events']}"
        )
    lines.append(f"mismatches_omitted={report['mismatches_omitted']}")
    return "\n".join(lines)


def _byte_limit(raw: str) -> int:
    message = f"must be an integer from 1 to {MAX_STREAM_BYTES}"
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not 0 < value <= MAX_STREAM_BYTES:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.sse_chunk_boundary",
        description="Replay one recorded provider event stream at every byte split and compare "
        "the parsed events with the unsplit replay.",
    )
    parser.add_argument("--stream", type=Path, help="recorded stream bytes (default: built-in recording)")
    parser.add_argument("--fault", choices=FAULTS, default=FAULT_NONE,
                        help="replay through a decoder with this chunk-boundary defect")
    parser.add_argument("--max-bytes", type=_byte_limit, default=DEFAULT_MAX_BYTES,
                        help="refuse a longer stream; the replay cost is quadratic")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on a mismatched split or an uncovered split class")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _load(path: Path | None, max_bytes: int) -> tuple[bytes, str]:
    if path is None:
        return FIXTURE, BUILTIN_SOURCE
    with path.open("rb") as handle:
        return handle.read(max_bytes + 1), str(path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        stream, source = _load(args.stream, args.max_bytes)
        report = build_report(stream, source, args.fault, args.max_bytes)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


_DST_SEEDS = tuple(range(16))
_DST_WORDS = ("a", "caf\u00e9", "\u65e5\u672c", "\U0001f600", "", " x", "[DONE]", "k: v", "25")
_DST_EVENTS = (
    Event("message_start", '{"type":"message_start"}', "evt-1", 3000),
    Event("content_block_delta", '{"delta":\n "caf\u00e9 \u65e5\u672c \U0001f600"}', "evt-2", 3000),
    Event("message", '{"delta":"na\u00efve"}', "evt-2", 3000),
    Event("message", "line one\n\nline three \u20ac", "evt-\u00e9", 3000),
    Event("message", "[DONE]", "evt-\u00e9", 3000),
)


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_reference() -> dict[str, Any]:
    assert _replay((FIXTURE,), FAULT_NONE) == Parsed(_DST_EVENTS, "evt-\u00e9", 3000)
    report = build_report(FIXTURE)
    assert canon(report) == canon(build_report(FIXTURE))
    assert report["ok"] and report["bytewise_identical"] and not report["uncovered"]
    assert report["splits"] == len(FIXTURE) + 1 and report["mismatched_splits"] == 0
    assert report["events"] == len(_DST_EVENTS) and not report["mismatches"]
    assert all(row["splits"] > 0 and row["mismatched"] == 0 for row in report["classes"].values())
    return report


def _dst_decoder_faults() -> None:
    expected = {FAULT_DECODE: (14, 0), FAULT_NEWLINE: (5, 0), FAULT_DISPATCH: (55, 39)}
    for fault, required in FAULT_CLASSES.items():
        report = build_report(FIXTURE, fault=fault)
        assert not report["ok"] and not report["bytewise_identical"] and not report["uncovered"]
        assert report["classes"][required]["mismatched"] == report["mismatched_splits"], fault
        assert all(required in row["classes"] for row in report["mismatches"])
        assert (report["mismatched_splits"], report["mismatches_omitted"]) == expected[fault], fault
        assert len(report["mismatches"]) == min(report["mismatched_splits"], MAX_REPORTED)
    assert expected[FAULT_DECODE][0] == build_report(FIXTURE)["classes"][MULTIBYTE]["splits"]


def _dst_stream_faults() -> None:
    variants = (
        (FIXTURE.replace(b"\r\n", b"\n"), [CRLF]),
        (FIXTURE.decode("utf-8").encode("ascii", "ignore"), [MULTIBYTE]),
        (b"data: caf\xc3\xa9\r\n\r\n", [MULTILINE]),
        (b": idle\n\n", list(REQUIRED_CLASSES)),
    )
    for stream, uncovered in variants:
        report = build_report(stream)
        assert not report["ok"] and report["uncovered"] == uncovered, uncovered
        assert report["mismatched_splits"] == 0 and report["bytewise_identical"]
    rejected = (b"", b"data: \xff\n\n", b"data: caf\xc3", b"x" * 17)
    for stream in rejected:
        try:
            build_report(stream, max_bytes=16)
        except ValueError:
            continue
        raise AssertionError(f"accepted {stream!r}")


def _dst_stream(rng: random.Random) -> bytes:
    lines: list[str] = []
    for _ in range(rng.randint(1, 5)):
        lines.extend(
            f"{name}: {rng.choice(_DST_WORDS)}"
            for name in ("event", "id", "retry", "", "other")
            if rng.random() < 0.3
        )
        lines.extend("data: " + rng.choice(_DST_WORDS) for _ in range(rng.randint(0, 3)))
        lines.append("")
    return "".join(line + rng.choice(("\r\n", "\n", "\r")) for line in lines).encode("utf-8")


def _dst_seeded() -> None:
    cuts_allowed = [offset for offset in range(1, len(FIXTURE)) if FIXTURE[offset] & 0xC0 != 0x80]
    for seed in _DST_SEEDS:
        rng = random.Random(seed)
        stream = _dst_stream(rng)
        report = build_report(stream)
        assert report["mismatched_splits"] == 0 and report["bytewise_identical"], seed
        expected = _replay((stream,), FAULT_NONE)
        cuts = sorted(rng.randrange(len(stream) + 1) for _ in range(4))
        chunks = [stream[left:right] for left, right in zip((0, *cuts), (*cuts, len(stream)), strict=True)]
        assert b"".join(chunks) == stream and _replay(chunks, FAULT_NONE) == expected, seed
        truncated = build_report(FIXTURE[: rng.choice(cuts_allowed)])
        assert truncated["mismatched_splits"] == 0 and truncated["bytewise_identical"], seed


def _dst_cli_reports(root: Path, clean: Mapping[str, Any]) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--stream", "--fault", "--max-bytes"))
    rendered = canon(clean) + "\n"
    assert _capture(lambda: main(("--json", "--strict"))) == (0, rendered, "")
    target = root / "nested" / "report.json"
    assert _capture(lambda: main(("--json", "--out", str(target)))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == rendered
    recorded = root / "recorded.sse"
    recorded.write_bytes(FIXTURE)
    code, output, errors = _capture(lambda: main(("--stream", str(recorded), "--json", "--strict")))
    assert code == 0 and errors == "" and json.loads(output) == {**clean, "source": str(recorded)}
    code, output, errors = _capture(lambda: main(("--max-bytes", str(len(FIXTURE)))))
    assert code == 0 and errors == "" and output == format_text(clean) + "\n"
    assert output.startswith("SSE chunk boundary replay: PASS\n") and "uncovered=none\n" in output
    args = build_parser().parse_args(())
    assert args.stream is None and args.out is None and args.fault == FAULT_NONE
    assert args.max_bytes == DEFAULT_MAX_BYTES and not args.strict and not args.json


def _dst_cli_failures(root: Path) -> None:
    for fault in FAULT_CLASSES:
        code, output, errors = _capture(lambda fault=fault: main(("--fault", fault, "--strict")))
        assert code == 1 and errors == "" and f"fault={fault} " in output
        assert output.startswith("SSE chunk boundary replay: FAIL\n") and "mismatch offset=" in output
    code, output, errors = _capture(lambda: main(("--fault", FAULT_NEWLINE, "--json")))
    assert code == 0 and errors == "" and not json.loads(output)["ok"]
    unix = root / "lf-only.sse"
    unix.write_bytes(FIXTURE.replace(b"\r\n", b"\n"))
    code, output, errors = _capture(lambda: main(("--stream", str(unix), "--strict")))
    assert code == 1 and errors == "" and "uncovered=crlf_pair\n" in output
    corrupt = root / "corrupt.sse"
    corrupt.write_bytes(FIXTURE[:4] + b"\xff" + FIXTURE[4:])
    usage = (
        ("--stream", str(root / "missing.sse")),
        ("--stream", str(root)),
        ("--stream", str(corrupt)),
        ("--stream", str(unix), "--max-bytes", "64"),
        ("--max-bytes", "8"),
        ("--max-bytes", "0"),
        ("--max-bytes", str(MAX_STREAM_BYTES + 1)),
        ("--max-bytes", "many"),
        ("--fault", "bogus"),
        ("--out",),
    )
    for argv in usage:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    clean = _dst_reference()
    _dst_decoder_faults()
    _dst_stream_faults()
    _dst_seeded()
    _dst_cli_reports(root, clean)
    _dst_cli_failures(root)


if __name__ == "__main__":
    raise SystemExit(main())
