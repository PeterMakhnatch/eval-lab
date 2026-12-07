from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shlex
import signal
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, Literal

from .rt_common import canon

SCHEMA = 1
DEFAULT_CC = "cc"
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 600.0
MAX_FLAGS = 64
MAX_FLAG_CHARS = 256
MAX_FIELDS = 64
MAX_NAME_CHARS = 128
MAX_PROCESS_OUTPUT = 64 * 1024
MAX_DETAIL = 4 * 1024
MAX_OBJECT_BYTES = 64 << 20
WORD = 8
HEAD = (0x52534142495F4831, 0x7061726974795F31)
TAIL = 0x52534142495F5431
SIDES = ("producer", "consumer")
ORDERS: tuple[Literal["little"], Literal["big"]] = ("little", "big")
RECORD_FACTS = ("byte_order", "size", "alignment")
FIELD_FACTS = (("offset", "offsets"), ("field_size", "field_sizes"))
RECORD = re.compile(r"(?:(?:struct|union) )?[A-Za-z_][A-Za-z0-9_]*")
FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[0-9]{1,6}\])*")
Runner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Probe:
    header: Path
    record: str
    fields: tuple[str, ...]
    producer_flags: tuple[str, ...]
    consumer_flags: tuple[str, ...]
    cc: str = DEFAULT_CC
    timeout: float = DEFAULT_TIMEOUT
    link: bool = True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.c_record_abi_parity",
        description=(
            "Compile one public C record with the producer flags and with the consumer flags. Read its size, "
            "its alignment and the offset and size of each named field from the 2 object files, and report "
            "each difference, also when the 2 objects link without a diagnostic."
        ),
        epilog=(
            "The compiled output never runs, so cross compilers work. Objects must hold plain data: LTO bitcode "
            "gives an unmeasured report. Relative paths in flags start at the current directory. The link step "
            "uses the consumer flags. Bit-fields cannot be named; name a flexible array member by its first "
            "element, for example data[0]. Use only a trusted compiler and header."
        ),
        allow_abbrev=False,
    )
    field_help = "member designator to compare, for example id or body.tag[2]; repeat for each field"
    flag_help = "{0} compiler flag, written as --{0}-flag=FLAG; repeat for each flag"
    timeout_help = "seconds allowed for each compiler process (default: 20)"
    parser.add_argument("--header", required=True, type=Path, help="public header that declares the record")
    parser.add_argument("--record", required=True, help="record type, for example 'struct packet' or packet_t")
    parser.add_argument("--field", action="append", default=[], metavar="NAME", help=field_help)
    for side in SIDES:
        parser.add_argument(f"--{side}-flag", action="append", default=[], metavar="FLAG", help=flag_help.format(side))
    parser.add_argument("--cc", default=DEFAULT_CC, help="C compiler driver executable (default: cc)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=timeout_help)
    parser.add_argument("--skip-link", action="store_true", help="do not link the 2 objects")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the status is ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def make_probe(
    header: Path, record: str, fields: Sequence[str], producer_flags: Sequence[str], consumer_flags: Sequence[str],
    cc: str = DEFAULT_CC, timeout: float = DEFAULT_TIMEOUT, link: bool = True,
) -> Probe:
    name = " ".join(record.split())
    if len(name) > MAX_NAME_CHARS or not RECORD.fullmatch(name):
        raise ValueError(f"record must be a struct, union or typedef name: {record!r}")
    if len(fields) > MAX_FIELDS or len(set(fields)) != len(fields):
        raise ValueError(f"expected at most {MAX_FIELDS} distinct fields")
    for field in fields:
        if len(field) > MAX_NAME_CHARS or not FIELD.fullmatch(field):
            raise ValueError(f"field must be a member designator such as id or body.tag[2]: {field!r}")
    for side, flags in zip(SIDES, (producer_flags, consumer_flags), strict=True):
        if len(flags) > MAX_FLAGS:
            raise ValueError(f"expected at most {MAX_FLAGS} {side} flags")
        if not all(0 < len(flag) <= MAX_FLAG_CHARS and "\0" not in flag for flag in flags):
            raise ValueError(f"{side} flags must be nonempty and at most {MAX_FLAG_CHARS} characters")
    if not 0 < len(cc) <= MAX_FLAG_CHARS or "\0" in cc:
        raise ValueError(f"compiler must be nonempty and at most {MAX_FLAG_CHARS} characters")
    if not (math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT):
        raise ValueError(f"timeout must be above 0 and at most {MAX_TIMEOUT:g} seconds")
    resolved = header.resolve()
    if not resolved.is_file():
        raise ValueError(f"header is not a regular file: {header}")
    if any(char in str(resolved) for char in '"\\\r\n'):
        raise ValueError("header path must not contain a quote, a backslash or a line break")
    return Probe(resolved, name, tuple(fields), tuple(producer_flags), tuple(consumer_flags), cc, timeout, link)


def _run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryFile() as output, subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
        env={**os.environ, "LC_ALL": "C"}, start_new_session=True,
    ) as process:
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            raise
        start = max(0, output.seek(0, os.SEEK_END) - MAX_PROCESS_OUTPUT)
        output.seek(start)
        text = output.read(MAX_PROCESS_OUTPUT).decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(argv, code, ("[output truncated]\n" if start else "") + text, "")


def _clip(text: str) -> str:
    return text if len(text) <= MAX_DETAIL else "[diagnostic truncated]\n" + text[-MAX_DETAIL:]


def _diagnostic(process: subprocess.CompletedProcess[str]) -> str:
    parts = [part.strip() for part in (process.stdout, process.stderr) if part.strip()]
    return _clip("\n".join(parts) or f"command exited with status {process.returncode}")


def _source(probe: Probe, side: str) -> str:
    assert side in SIDES
    facts = ["sizeof(rs_abi_record)", "offsetof(struct rs_abi_align, value)"]
    facts.extend(f"offsetof(rs_abi_record, {field})" for field in probe.fields)
    facts.extend(f"sizeof(((rs_abi_record *)0)->{field})" for field in probe.fields)
    words = [f"0x{word:016X}ULL" for word in HEAD] + [f"{len(facts)}ULL"]
    words += [f"(unsigned long long)({fact})" for fact in facts] + [f"0x{TAIL:016X}ULL"]
    lines = [
        "#include <stddef.h>",
        f'#include "{probe.header}"',
        f"typedef {probe.record} rs_abi_record;",
        "struct rs_abi_align { char pad; rs_abi_record value; };",
        "typedef char rs_abi_word[sizeof(unsigned long long) == 8 ? 1 : -1];",
        f"extern const unsigned long long rs_abi_{side}[];",
        f"const unsigned long long rs_abi_{side}[] = {{",
        *(f"    {word}," for word in words),
        "};",
    ]
    if side == "consumer":
        lines.append("extern const unsigned long long rs_abi_producer[];")
        lines.append("int main(void) { return rs_abi_producer[0] == rs_abi_consumer[0] ? 0 : 1; }")
    return "\n".join(lines) + "\n"


def _layout(data: bytes, fields: Sequence[str]) -> dict[str, Any]:
    assert len(fields) <= MAX_FIELDS and len(data) <= MAX_OBJECT_BYTES
    found: list[tuple[Literal["little", "big"], int]] = []
    for order in ORDERS:
        head = b"".join(word.to_bytes(WORD, order) for word in HEAD)
        position = data.find(head)
        if position >= 0:
            found.append((order, position + len(head)))
            if data.find(head, position + 1) >= 0:
                raise ValueError("object file holds more than one layout table")
    if len(found) != 1:
        raise ValueError("object file holds no layout table; the object must hold plain data, not LTO bitcode")
    order, start = found[0]
    count = 2 * len(fields) + 2
    end = start + (count + 2) * WORD
    if end > len(data):
        raise ValueError("layout table is truncated")
    words = [int.from_bytes(data[at:at + WORD], order) for at in range(start, end, WORD)]
    if words[0] != count or words[-1] != TAIL:
        raise ValueError("layout table is damaged")
    size, alignment, *rest = words[1:-1]
    offsets, widths = rest[:len(fields)], rest[len(fields):]
    if alignment < 1 or alignment & (alignment - 1) or size % alignment or any(at > size for at in offsets):
        raise ValueError("layout table holds an implausible record layout")
    return {
        "size": size, "alignment": alignment, "byte_order": order,
        "offsets": dict(zip(fields, offsets, strict=True)), "field_sizes": dict(zip(fields, widths, strict=True)),
    }


def _compile(probe: Probe, side: str, work: Path, runner: Runner) -> dict[str, Any]:
    flags = probe.producer_flags if side == "producer" else probe.consumer_flags
    source = work / f"{side}.c"
    target = work / f"{side}.o"
    source.write_text(_source(probe, side), encoding="utf-8")
    process = runner((probe.cc, *flags, "-c", str(source), "-o", str(target)), probe.timeout)
    if process.returncode != 0:
        raise ValueError(_diagnostic(process))
    if target.is_symlink() or not target.is_file():
        raise ValueError("compiler returned success without an object file")
    if target.stat().st_size > MAX_OBJECT_BYTES:
        raise ValueError(f"object file is larger than {MAX_OBJECT_BYTES} bytes")
    return _layout(target.read_bytes(), probe.fields)


def _link(probe: Probe, work: Path, runner: Runner) -> tuple[str, str]:
    if not probe.link:
        return "skipped", ""
    target = work / "linked"
    argv = (probe.cc, *probe.consumer_flags, str(work / "producer.o"), str(work / "consumer.o"), "-o", str(target))
    try:
        process = runner(argv, probe.timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "failed", _clip(str(exc)) or type(exc).__name__
    if process.returncode != 0:
        return "failed", _diagnostic(process)
    if not target.is_file():
        return "failed", "linker returned success without an output file"
    return "linked", ""


def _verdict(probe: Probe, report: dict[str, Any]) -> None:
    producer, consumer = report["producer"], report["consumer"]
    pairs = [(kind, probe.record, producer[kind], consumer[kind]) for kind in RECORD_FACTS]
    pairs.extend(
        (kind, field, producer[key][field], consumer[key][field]) for kind, key in FIELD_FACTS for field in probe.fields
    )
    rows = [{"kind": kind, "name": name, "producer": left, "consumer": right} for kind, name, left, right in pairs]
    rows = [row for row in rows if row["producer"] != row["consumer"]]
    note = {"linked": "; both builds link", "failed": "; the link failed", "skipped": ""}[report["link"]]
    agree = f"producer and consumer agree on {probe.record}: size, alignment and {len(probe.fields)} named fields"
    report.update(
        mismatches=rows, stage="compare", status="mismatch" if rows else "ok",
        detail=f"layout mismatches in {probe.record}: {len(rows)}{note}" if rows else agree,
        silent=bool(rows) and report["link"] == "linked",
    )


def build_report(probe: Probe, runner: Runner = _run, root: Path | None = None) -> dict[str, Any]:
    assert isinstance(probe, Probe) and probe.header.is_absolute()
    assert len(probe.fields) <= MAX_FIELDS and 0 < probe.timeout <= MAX_TIMEOUT
    sides: dict[str, dict[str, Any]] = {
        side: {"flags": list(flags), "size": None, "alignment": None, "byte_order": None, "offsets": {}, "field_sizes": {}}
        for side, flags in zip(SIDES, (probe.producer_flags, probe.consumer_flags), strict=True)
    }
    report: dict[str, Any] = {
        "schema": SCHEMA, "status": "unmeasured", "stage": "producer_compile", "detail": "",
        "header": str(probe.header), "record": probe.record, "fields": list(probe.fields), "cc": probe.cc,
        **sides, "mismatches": [], "link": "not_run", "link_detail": "", "silent": False,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="c-record-abi-parity-", dir=root) as raw:
            work = Path(raw)
            for side in SIDES:
                report["stage"] = f"{side}_compile"
                sides[side].update(_compile(probe, side, work, runner))
            report["link"], report["link_detail"] = _link(probe, work, runner)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report["detail"] = _clip(str(exc)) or type(exc).__name__
        return report
    _verdict(probe, report)
    assert (report["status"] == "mismatch") == bool(report["mismatches"])
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"status={report['status']} stage={report['stage']} link={report['link']} "
        f"silent={str(report['silent']).lower()} record={report['record']}"
    ]
    for side in SIDES:
        row = report[side]
        flags = shlex.join(row["flags"]) or "none"
        fields = ",".join(f"{name}@{at}+{row['field_sizes'][name]}" for name, at in row["offsets"].items())
        measured = f"size={row['size']} alignment={row['alignment']} byte_order={row['byte_order']} fields={fields or 'none'}"
        lines.append(f"{side} {'unmeasured' if row['size'] is None else measured} flags={flags}")
    lines.extend(
        "MISMATCH {kind} {name} producer={producer} consumer={consumer}".format(**row) for row in report["mismatches"]
    )
    lines.append(report["detail"])
    if report["link_detail"]:
        lines.append(f"link: {report['link_detail']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        probe = make_probe(
            args.header, args.record, args.field, args.producer_flag, args.consumer_flag,
            args.cc, args.timeout, not args.skip_link,
        )
        report = build_report(probe, _run)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and report["status"] != "ok")


DST_SEEDS = tuple(range(40))
DST_RECORD = "struct rs_dst_record"
DST_MEMBERS = (("id", 4), ("offset", 8), ("kind", 1), ("tag", 2))
DST_HEADER = (
    "#include <stdint.h>\nstruct rs_dst_record {\n#ifdef RS_WIDE_ID\n    uint64_t id;\n#else\n    uint32_t id;\n"
    "#endif\n    uint64_t offset;\n    uint8_t kind;\n    uint16_t tag;\n};\n"
)
DST_FLAG_POOL = (
    (), ("-fpack-struct=1",), ("-fpack-struct=2",), ("-fpack-struct=4",), ("-DRS_WIDE_ID",),
    ("-mbig-endian",), ("-DRS_WIDE_ID", "-fpack-struct=2"), ("-O2", "-g"),
)
DST_COMPILE_FAULTS = (
    ("compile_error", "unknown type name"), ("timeout", "timed out"), ("missing_cc", "cc-dst"),
    ("no_object", "without an object file"), ("lto", "no layout table"), ("duplicate", "more than one layout table"),
    ("truncated", "truncated"), ("bad_count", "damaged"), ("bad_tail", "damaged"), ("implausible", "implausible"),
)
DST_LINK_FAULTS = (("error", "incompatible"), ("timeout", "timed out"), ("no_output", "without an output file"))
DST_FAKE_CC = """#!/bin/sh
image=
for arg in "$@"; do
  case "$arg" in
    -DRS_DST_IMAGE=*) image=${arg#-DRS_DST_IMAGE=} ;;
    -DRS_DST_SLEEP) exec sleep 5 ;;
  esac
  out=$arg
done
if [ -z "$image" ]; then echo "record.h:1: error: unknown type name" >&2; exit 1; fi
exec cp "$image" "$out"
"""


class _DstToolchain:
    def __init__(self, seed: int, members: Sequence[tuple[str, int]], fault: str = "") -> None:
        assert 0 < len(members) <= MAX_FIELDS
        self.noise = random.Random(seed)
        self.members = tuple(members)
        self.fault = fault
        self.trace: list[str] = []

    def layout(self, flags: Sequence[str], fields: Sequence[str]) -> dict[str, Any]:
        packs = [int(flag.partition("=")[2]) for flag in flags if flag.startswith("-fpack-struct=")]
        pack = packs[-1] if packs else 8
        offset, alignment, offsets, widths = 0, 1, {}, {}
        for index, (name, width) in enumerate(self.members):
            width = 8 if index == 0 and "-DRS_WIDE_ID" in flags else width
            step = min(width, pack)
            offset = -(-offset // step) * step
            offsets[name], widths[name] = offset, width
            offset += width
            alignment = max(alignment, step)
        return {
            "size": -(-offset // alignment) * alignment, "alignment": alignment,
            "byte_order": "big" if "-mbig-endian" in flags else "little",
            "offsets": {field: offsets[field] for field in fields},
            "field_sizes": {field: widths[field] for field in fields},
        }

    def image(self, layout: Mapping[str, Any], fault: str = "") -> bytes:
        values = [layout["size"], layout["alignment"], *layout["offsets"].values(), *layout["field_sizes"].values()]
        if fault == "implausible":
            values[1] = 3
        words = [*HEAD, len(values) + (fault == "bad_count"), *values, TAIL ^ (fault == "bad_tail")]
        table = b"".join(word.to_bytes(WORD, layout["byte_order"]) for word in words)
        if fault == "lto":
            table = b"BC\xc0\xde"
        if fault == "duplicate":
            table += table
        prefix = self.noise.randbytes(self.noise.randrange(64))
        if fault == "truncated":
            return prefix + table[:-WORD - 3]
        return prefix + table + self.noise.randbytes(self.noise.randrange(64))

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        assert len(self.trace) < 3 and argv[0] == "cc-dst" and timeout == DEFAULT_TIMEOUT
        assert argv[-2] == "-o" and Path(argv[-1]).is_absolute()
        if "-c" not in argv:
            self.trace.append("link")
            assert [Path(arg).name for arg in argv[-4:-2]] == ["producer.o", "consumer.o"]
            assert all(Path(arg).is_file() for arg in argv[-4:-2])
            if self.fault == "link:timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            if self.fault == "link:error":
                return subprocess.CompletedProcess(argv, 1, "", "ld: producer.o is incompatible with the output")
            if self.fault != "link:no_output":
                Path(argv[-1]).touch()
            return subprocess.CompletedProcess(argv, 0, "", "")
        source = Path(argv[argv.index("-c") + 1])
        side = source.stem
        self.trace.append(side)
        text = source.read_text(encoding="utf-8")
        assert f"const unsigned long long rs_abi_{side}[] = " in text
        assert ("int main(void)" in text) == (side == "consumer") and "record.h" in text
        fault = self.fault.removeprefix(side + ":") if self.fault.startswith(side + ":") else ""
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if fault == "missing_cc":
            raise FileNotFoundError("cc-dst")
        if fault == "compile_error":
            return subprocess.CompletedProcess(argv, 1, "", "record.h:4:5: error: unknown type name 'u64'")
        if fault != "no_object":
            fields = re.findall(r"offsetof\(rs_abi_record, ([^)]+)\)", text)
            layout = self.layout(argv[1:argv.index("-c")], fields)
            Path(argv[-1]).write_bytes(self.image(layout, fault))
        return subprocess.CompletedProcess(argv, 0, "", "")


def _dst_report(
    root: Path, fields: Sequence[str], left: Sequence[str], right: Sequence[str], toolchain: _DstToolchain
) -> dict[str, Any]:
    probe = make_probe(root / "record.h", "struct   rs_dst_record", fields, left, right, "cc-dst")
    report = build_report(probe, toolchain, root)
    assert json.loads(canon(report)) == report and report["schema"] == SCHEMA and report["record"] == DST_RECORD
    assert report["status"] in ("ok", "mismatch", "unmeasured") and report["detail"]
    assert (report["status"] == "unmeasured") == (report["stage"] != "compare")
    assert (report["status"] == "unmeasured") == (report["link"] == "not_run")
    assert (report["status"] == "mismatch") == bool(report["mismatches"])
    assert report["silent"] == (report["status"] == "mismatch" and report["link"] == "linked")
    assert bool(report["link_detail"]) == (report["link"] == "failed")
    assert not list(root.glob("c-record-abi-parity-*"))
    assert format_text(report).startswith(f"status={report['status']} stage={report['stage']} ")
    return report


def _dst_headline(root: Path) -> None:
    fields = [name for name, _ in DST_MEMBERS]
    toolchain = _DstToolchain(0, DST_MEMBERS)
    report = _dst_report(root, fields, (), ("-fpack-struct=1",), toolchain)
    assert toolchain.trace == ["producer", "consumer", "link"]
    assert (report["status"], report["link"], report["silent"]) == ("mismatch", "linked", True)
    assert report["producer"]["offsets"] == {"id": 0, "offset": 8, "kind": 16, "tag": 18}
    assert report["consumer"]["offsets"] == {"id": 0, "offset": 4, "kind": 12, "tag": 13}
    assert report["producer"]["field_sizes"] == report["consumer"]["field_sizes"] == dict(DST_MEMBERS)
    assert [tuple(row.values()) for row in report["mismatches"]] == [
        ("size", DST_RECORD, 24, 15), ("alignment", DST_RECORD, 8, 1),
        ("offset", "offset", 8, 4), ("offset", "kind", 16, 12), ("offset", "tag", 18, 13),
    ]
    text = format_text(report)
    assert "both builds link" in report["detail"] and "MISMATCH offset tag producer=18 consumer=13" in text
    assert "consumer size=15 alignment=1 byte_order=little fields=id@0+4,offset@4+8,kind@12+1,tag@13+2" in text
    cases = (
        (fields, ("-O2",), ("-g",), []),
        (["tag", "id"], ("-DRS_WIDE_ID",), (), [("field_size", "id", 8, 4)]),
        (["tag"], ("-DRS_WIDE_ID",), (), []),
        ([], ("-mbig-endian",), (), [("byte_order", DST_RECORD, "big", "little")]),
    )
    for seed, (names, left, right, expected) in enumerate(cases, 1):
        row = _dst_report(root, names, left, right, _DstToolchain(seed, DST_MEMBERS))
        assert [tuple(item.values()) for item in row["mismatches"]] == expected, (seed, row["mismatches"])
        assert (row["status"], row["link"]) == ("mismatch" if expected else "ok", "linked")
        assert row["producer"]["size"] == row["consumer"]["size"] == 24
    text = _source(make_probe(root / "record.h", "packet_t", ["body.tag[2]"], (), ()), "producer")
    assert "typedef packet_t rs_abi_record;" in text and "offsetof(rs_abi_record, body.tag[2])" in text
    assert "sizeof(((rs_abi_record *)0)->body.tag[2])" in text and "int main" not in text


def _dst_seeded(root: Path, seed: int) -> None:
    choice = random.Random(seed)
    members = [(f"m{index}", choice.choice((1, 2, 4, 8))) for index in range(choice.randint(1, 8))]
    fields = choice.sample([name for name, _ in members], choice.randint(0, len(members)))
    left, right = choice.choice(DST_FLAG_POOL), choice.choice(DST_FLAG_POOL)
    model = _DstToolchain(seed, members)
    expected = {"producer": model.layout(left, fields), "consumer": model.layout(right, fields)}
    forward, replay, swapped = (
        _dst_report(root, fields, *flags, _DstToolchain(seed, members))
        for flags in ((left, right), (left, right), (right, left))
    )
    assert canon(forward) == canon(replay)
    for side in SIDES:
        assert {key: forward[side][key] for key in expected[side]} == expected[side], (seed, side)
    left_row, right_row = expected["producer"], expected["consumer"]
    differing = [(kind, DST_RECORD) for kind in RECORD_FACTS if left_row[kind] != right_row[kind]]
    for kind, key in FIELD_FACTS:
        differing.extend((kind, name) for name in fields if left_row[key][name] != right_row[key][name])
    assert [(row["kind"], row["name"]) for row in forward["mismatches"]] == differing, seed
    assert forward["status"] == ("mismatch" if differing else "ok") and forward["link"] == "linked"
    assert swapped["mismatches"] == [
        {**row, "producer": row["consumer"], "consumer": row["producer"]} for row in forward["mismatches"]
    ]


def _dst_faults(root: Path) -> None:
    fields = [name for name, _ in DST_MEMBERS]
    for seed, (fault, marker) in enumerate(DST_COMPILE_FAULTS):
        for count, side in enumerate(SIDES, 1):
            toolchain = _DstToolchain(seed, DST_MEMBERS, f"{side}:{fault}")
            report = _dst_report(root, fields, (), ("-fpack-struct=1",), toolchain)
            assert toolchain.trace == list(SIDES[:count]), (fault, side)
            assert (report["status"], report["stage"]) == ("unmeasured", f"{side}_compile")
            assert marker in report["detail"] and report[side]["size"] is None, (fault, report["detail"])
            assert (report["producer"]["size"] == 24) == (side == "consumer")
            assert f"{side} unmeasured flags=" in format_text(report)
    for seed, (fault, marker) in enumerate(DST_LINK_FAULTS):
        toolchain = _DstToolchain(seed, DST_MEMBERS, f"link:{fault}")
        report = _dst_report(root, fields, (), ("-fpack-struct=1",), toolchain)
        assert (report["status"], report["link"], report["silent"]) == ("mismatch", "failed", False)
        assert marker in report["link_detail"] and len(report["mismatches"]) == 5
        assert "the link failed" in report["detail"] and "link: " in format_text(report)
    text = _diagnostic(subprocess.CompletedProcess(("cc-dst",), 1, "", "x" * (MAX_DETAIL + 1)))
    assert text.startswith("[diagnostic truncated]\n") and len(text) < MAX_DETAIL + 32
    assert _diagnostic(subprocess.CompletedProcess(("cc-dst",), 7, " ", "")) == "command exited with status 7"


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    base = ("--header", str(root / "record.h"), "--record", DST_RECORD)
    code, output, errors = _dst_capture(("--help",))
    options = ("--json", "--strict", "--out", "--producer-flag", "--consumer-flag", "--skip-link")
    assert code == 0 and not errors and all(option in output for option in options)
    bad = (
        ("--record", "struct a; int b"), ("--record", "enum color"), ("--field", "a b"), ("--field", "id)"),
        ("--field", "id", "--field", "id"), ("--timeout", "nan"), ("--timeout", "0"), ("--timeout", "601"),
        ("--producer-flag=",), ("--consumer-flag=" + "x" * (MAX_FLAG_CHARS + 1),), ("--cc", ""),
        ("--header", str(root / "absent.h")), ("--header", str(root)), ("--producer-flag", "-m32"), ("--unknown",),
    )
    for extra in bad:
        code, output, errors = _dst_capture((*base, *extra))
        assert code == 2 and output == "" and "error:" in errors, extra
    code, output, errors = _dst_capture(("--record", DST_RECORD))
    assert code == 2 and output == "" and "--header" in errors
    args = build_parser().parse_args(base)
    assert args.cc == DEFAULT_CC and args.timeout == DEFAULT_TIMEOUT and args.field == []
    assert not (args.strict or args.json or args.skip_link) and args.out is None
    fake = root / "fake-cc"
    fake.write_text(DST_FAKE_CC, encoding="ascii")
    fake.chmod(0o755)
    model = _DstToolchain(7, DST_MEMBERS)
    images = {}
    for name, flags in (("plain", ()), ("packed", ("-fpack-struct=1",))):
        images[name] = f"-DRS_DST_IMAGE={root / (name + '.bin')}"
        (root / f"{name}.bin").write_bytes(model.image(model.layout(flags, ("offset", "tag"))))
    probe = (*base, "--cc", str(fake), "--field", "offset", "--field", "tag", f"--producer-flag={images['plain']}")
    silent = (*probe, f"--consumer-flag={images['packed']}")
    out = root / "nested" / "report.json"
    code, output, errors = _dst_capture((*silent, "--json", "--strict", "--out", str(out)))
    report = json.loads(out.read_text(encoding="utf-8"))
    assert (code, output, errors) == (1, "", "") and out.read_text(encoding="utf-8") == canon(report) + "\n"
    assert (report["status"], report["link"], report["silent"]) == ("mismatch", "linked", True)
    assert [row["name"] for row in report["mismatches"]] == [DST_RECORD, DST_RECORD, "offset", "tag"]
    code, output, errors = _dst_capture((*silent, "--skip-link"))
    assert code == 0 and not errors and "link=skipped silent=false" in output
    assert "MISMATCH offset offset producer=8 consumer=4" in output and shlex.quote(images["plain"]) in output
    code, output, errors = _dst_capture((*probe, f"--consumer-flag={images['plain']}", "--strict", "--json"))
    assert code == 0 and not errors and json.loads(output)["status"] == "ok"
    assert output == canon(json.loads(output)) + "\n"
    slow = (*silent, "--strict", "--json", "--producer-flag=-DRS_DST_SLEEP", "--timeout", "0.05")
    cases = (
        ((*probe, "--strict", "--json"), "consumer_compile", "unknown type name"),
        (slow, "producer_compile", "timed out"),
        ((*base, "--cc", str(root / "absent-cc"), "--strict", "--json"), "producer_compile", "absent-cc"),
    )
    for argv, stage, marker in cases:
        code, output, errors = _dst_capture(argv)
        report = json.loads(output)
        assert code == 1 and not errors and (report["status"], report["stage"]) == ("unmeasured", stage)
        assert marker in report["detail"], report["detail"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    (root / "record.h").write_text(DST_HEADER, encoding="ascii")
    _dst_headline(root)
    assert len(DST_SEEDS) <= 256
    for seed in DST_SEEDS:
        _dst_seeded(root, seed)
    _dst_faults(root)
    _dst_cli(root)
    assert not list(root.glob("c-record-abi-parity-*"))


if __name__ == "__main__":
    raise SystemExit(main())
