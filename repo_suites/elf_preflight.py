from __future__ import annotations

import argparse
import json
import struct
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any, cast
from unittest.mock import patch

from .rt_common import canon

SCHEMA, ELF_PROBE = 1, 64
ELF_MAGIC = b"\x7fELF"
ELFCLASS32, ELFCLASS64 = 1, 2
ELFDATA2LSB, ELFDATA2MSB, EV_CURRENT = 1, 2, 1
ET_EXEC, ET_DYN, PT_LOAD, PT_INTERP = 2, 3, 1, 3
EM_386, EM_ARM, EM_PPC64, EM_S390 = 3, 40, 21, 22
EM_X86_64, EM_AARCH64, EM_RISCV, EM_LOONGARCH = 62, 183, 243, 258
MAX_ENTRIES, MAX_PARTS, MAX_PATH = 256, 64, 4096
MAX_PHNUM, MAX_INTERP, MAX_PREFIX = 128, 4096, 1 << 20
VERDICTS = ("static", "dynamic", "wrong_architecture", "missing_loader", "invalid")
OK_VERDICTS = ("static", "dynamic")
ArchSpec = tuple[str, int, int, str]
ARCHES: dict[str, ArchSpec] = {
    "i386": ("i386", ELFCLASS32, EM_386, "little"),
    "386": ("i386", ELFCLASS32, EM_386, "little"),
    "linux/386": ("i386", ELFCLASS32, EM_386, "little"),
    "x86_64": ("x86_64", ELFCLASS64, EM_X86_64, "little"),
    "amd64": ("x86_64", ELFCLASS64, EM_X86_64, "little"),
    "linux/amd64": ("x86_64", ELFCLASS64, EM_X86_64, "little"),
    "arm": ("arm", ELFCLASS32, EM_ARM, "little"),
    "linux/arm/v7": ("arm", ELFCLASS32, EM_ARM, "little"),
    "aarch64": ("aarch64", ELFCLASS64, EM_AARCH64, "little"),
    "arm64": ("aarch64", ELFCLASS64, EM_AARCH64, "little"),
    "linux/arm64": ("aarch64", ELFCLASS64, EM_AARCH64, "little"),
    "riscv64": ("riscv64", ELFCLASS64, EM_RISCV, "little"),
    "linux/riscv64": ("riscv64", ELFCLASS64, EM_RISCV, "little"),
    "ppc64le": ("ppc64le", ELFCLASS64, EM_PPC64, "little"),
    "linux/ppc64le": ("ppc64le", ELFCLASS64, EM_PPC64, "little"),
    "s390x": ("s390x", ELFCLASS64, EM_S390, "big"),
    "linux/s390x": ("s390x", ELFCLASS64, EM_S390, "big"),
    "loongarch64": ("loongarch64", ELFCLASS64, EM_LOONGARCH, "little"),
}
MACHINE_NAMES = {spec[2]: spec[0] for spec in ARCHES.values()}
_HEADER_LAYOUT = {ELFCLASS32: (52, 32, "HHIIIIIHHHHHH"), ELFCLASS64: (64, 56, "HHIQQQIHHHHHH")}
_PHDR_LAYOUT = {ELFCLASS32: (32, "IIIIIIII", 1, 4), ELFCLASS64: (56, "IIQQQQQQ", 2, 5)}
_EXPECTED: dict[str, tuple[str, str, bool | None]] = {
    "bin/static": ("static", "static", None),
    "bin/dynamic": ("dynamic", "dynamic", True),
    "bin/missing": ("missing_loader", "dynamic", False),
    "bin/wrong": ("wrong_architecture", "static", None),
    "bin/wrong-dyn": ("wrong_architecture", "dynamic", True),
    "bin/both": ("wrong_architecture", "dynamic", False),
    "bin/pie": ("static", "static", None),
    "bin/bad": ("invalid", "", None),
    "bin/escape": ("invalid", "", None),
}


@dataclass(frozen=True)
class Header:
    ei_class: int
    endian: str
    e_type: int
    e_machine: int
    e_entry: int
    e_phoff: int
    e_phentsize: int
    e_phnum: int


@dataclass(frozen=True)
class Image:
    ei_class: int
    endian: str
    e_type: int
    e_machine: int
    interp: str | None


def _arch_arg(raw: str) -> str:
    spec = ARCHES.get(raw)
    if spec is None:
        raise argparse.ArgumentTypeError(f"unknown architecture: {raw}")
    return spec[0]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.elf_preflight",
        description="Check native ELF entrypoints against a target architecture and root filesystem without executing them.",
    )
    parser.add_argument("--arch", type=_arch_arg, required=True, help="target architecture or platform")
    parser.add_argument("--root", type=Path, required=True, help="root filesystem for dynamic loaders")
    parser.add_argument("--endian", choices=("little", "big"), help="override the architecture endian")
    parser.add_argument("entrypoints", nargs="+", help="entrypoint paths inside the root filesystem")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every entrypoint is valid")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _mark(endian: str) -> str:
    assert endian in ("little", "big")
    return "<" if endian == "little" else ">"


def _read_prefix(path: Path, size: int) -> bytes:
    assert isinstance(path, Path) and 0 < size <= MAX_PREFIX
    with path.open("rb") as handle:
        blob = handle.read(size)
    assert isinstance(blob, bytes) and len(blob) <= size
    return blob


def _unpack(fmt: str, data: bytes, offset: int) -> tuple[int, ...]:
    values = struct.unpack_from(fmt, data, offset)
    assert all(type(item) is int for item in values)
    return cast(tuple[int, ...], values)


def _header_fields(data: bytes) -> Header | None:
    if len(data) < 16 or data[:4] != ELF_MAGIC or data[6] != EV_CURRENT:
        return None
    ei_class, ei_data = data[4], data[5]
    if ei_class not in _HEADER_LAYOUT or ei_data not in (ELFDATA2LSB, ELFDATA2MSB):
        return None
    endian = "little" if ei_data == ELFDATA2LSB else "big"
    ehsize, phentsize, fmt = _HEADER_LAYOUT[ei_class]
    if len(data) < ehsize:
        return None
    fields = _unpack(_mark(endian) + fmt, data, 16)
    assert len(fields) == 13
    e_type, e_machine, e_version, e_entry, e_phoff = fields[:5]
    e_ehsize, e_phentsize, e_phnum = fields[7], fields[8], fields[9]
    if e_version != EV_CURRENT or e_ehsize < ehsize or e_phentsize < phentsize:
        return None
    if e_phoff < e_ehsize or e_phnum > MAX_PHNUM:
        return None
    return Header(ei_class, endian, e_type, e_machine, e_entry, e_phoff, e_phentsize, e_phnum)


def _phdr(data: bytes, header: Header, offset: int) -> tuple[int, int, int] | None:
    width, fmt, off_i, size_i = _PHDR_LAYOUT[header.ei_class]
    if offset < 0 or offset + width > len(data):
        return None
    fields = _unpack(_mark(header.endian) + fmt, data, offset)
    return fields[0], fields[off_i], fields[size_i]


def _scan_phdrs(data: bytes, header: Header) -> tuple[bool, tuple[int, int] | None, str]:
    minimum = 52 if header.ei_class == ELFCLASS32 else 64
    if header.e_phnum == 0 or header.e_phoff < minimum:
        return False, None, "invalid program headers"
    has_load, interp = False, None
    for index in range(header.e_phnum):
        assert index < MAX_PHNUM
        found = _phdr(data, header, header.e_phoff + index * header.e_phentsize)
        if found is None:
            return False, None, "truncated program header"
        p_type, p_offset, p_filesz = found
        if p_type == PT_LOAD:
            has_load = True
        elif p_type == PT_INTERP:
            if interp is not None:
                return False, None, "duplicate interpreter"
            interp = (p_offset, p_filesz)
    return has_load, interp, ""


def _ensure(path: Path, blob: bytes, need: int, detail: str) -> tuple[bytes | None, str]:
    assert 0 < need <= MAX_PREFIX and detail
    if len(blob) >= need:
        return blob, ""
    try:
        loaded = _read_prefix(path, need)
    except OSError as exc:
        return None, type(exc).__name__
    return (loaded, "") if len(loaded) >= need else (None, detail)


def _interp_text(data: bytes, offset: int, size: int) -> str | None:
    if size <= 1 or size > MAX_INTERP or offset < 0 or offset + size > len(data):
        return None
    text, sep, _rest = data[offset:offset + size].partition(b"\x00")
    if not sep or not text.isascii() or any(byte < 32 or byte > 126 for byte in text):
        return None
    path = text.decode("ascii")
    parts = PurePosixPath(path).parts
    if not path.startswith("/") or ".." in parts or len(path) > MAX_PATH or len(parts) > MAX_PARTS:
        return None
    return path


def _read_interp(path: Path, blob: bytes, span: tuple[int, int] | None) -> tuple[str | None, str]:
    if span is None:
        return None, ""
    offset, size = span
    if size <= 1 or size > MAX_INTERP or offset < 0 or offset + size > MAX_PREFIX:
        return None, "malformed interpreter"
    data, error = _ensure(path, blob, offset + size, "malformed interpreter")
    if error or data is None:
        return None, error or "malformed interpreter"
    text = _interp_text(data, offset, size)
    return (text, "") if text is not None else (None, "malformed interpreter")


def _load_image(path: Path) -> tuple[Image | None, str]:
    try:
        probed = _read_prefix(path, ELF_PROBE)
    except OSError as exc:
        return None, type(exc).__name__
    header = _header_fields(probed)
    if header is None:
        return None, "not an ELF"
    span = header.e_phoff + header.e_phnum * header.e_phentsize
    if header.e_phnum == 0 or span > MAX_PREFIX:
        return None, "invalid program headers"
    data, error = _ensure(path, probed, span, "truncated program headers")
    if error or data is None:
        return None, error or "truncated program headers"
    has_load, interp_span, scan_error = _scan_phdrs(data, header)
    if scan_error:
        return None, scan_error
    interp, interp_error = _read_interp(path, data, interp_span)
    if interp_error:
        return None, interp_error
    if header.e_type not in (ET_EXEC, ET_DYN) or header.e_entry == 0 or not has_load:
        return None, "not an executable entrypoint"
    return Image(header.ei_class, header.endian, header.e_type, header.e_machine, interp), ""


def _locate(root: Path, raw: str, kind: str) -> tuple[Path | None, str]:
    assert kind in ("entrypoint", "interpreter") and root.is_absolute() and root == root.resolve()
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PATH or "\x00" in raw:
        return None, f"malformed {kind} path"
    parts = PurePosixPath(raw.lstrip("/")).parts
    if not parts or len(parts) > MAX_PARTS or any(part in ("", "..") for part in parts):
        return None, f"malformed {kind} path"
    try:
        resolved = root.joinpath(*parts).resolve()
    except OSError as exc:
        return None, type(exc).__name__
    try:
        resolved.relative_to(root)
    except ValueError:
        return None, f"{kind} path escapes root filesystem"
    return resolved, ""


def _entry(
    path: str, verdict: str, linkage: str, image: Image | None,
    loader_present: bool | None, findings: Sequence[str], detail: str,
) -> dict[str, Any]:
    assert verdict in VERDICTS and linkage in ("", "static", "dynamic")
    assert len(findings) <= len(VERDICTS)
    return {
        "path": path, "verdict": verdict, "linkage": linkage,
        "machine": MACHINE_NAMES.get(image.e_machine, f"em_{image.e_machine}") if image else "",
        "e_machine": None if image is None else image.e_machine,
        "ei_class": None if image is None else image.ei_class,
        "endian": "" if image is None else image.endian,
        "e_type": None if image is None else image.e_type,
        "interp": None if image is None else image.interp,
        "loader_present": loader_present, "findings": list(findings), "detail": detail,
    }


def _loader_state(root: Path, interp: str) -> tuple[bool, str]:
    located, detail = _locate(root, interp, "interpreter")
    if located is None or not located.is_file() or located.is_symlink():
        return False, detail or "dynamic loader is absent"
    return True, ""


def _classify(path: str, image: Image, target: tuple[int, int, str], root: Path) -> dict[str, Any]:
    ei_class, machine, endian = target
    findings: list[str] = []
    if image.ei_class != ei_class or image.e_machine != machine or image.endian != endian:
        findings.append("wrong_architecture")
    loader_present: bool | None = None
    loader_detail = ""
    linkage = "static" if image.interp is None else "dynamic"
    if image.interp is not None:
        loader_present, loader_detail = _loader_state(root, image.interp)
        if not loader_present:
            findings.append("missing_loader")
    if "wrong_architecture" in findings:
        verdict = "wrong_architecture"
    elif "missing_loader" in findings:
        verdict = "missing_loader"
    else:
        verdict = linkage
    parts: list[str] = []
    if "wrong_architecture" in findings:
        name = MACHINE_NAMES.get(image.e_machine, f"em_{image.e_machine}")
        parts.append(f"machine={name} class={image.ei_class} endian={image.endian}")
    if "missing_loader" in findings:
        parts.append(loader_detail or "dynamic loader is absent")
    return _entry(path, verdict, linkage, image, loader_present, findings, "; ".join(parts))


def _check_one(root: Path, raw: str, target: tuple[int, int, str]) -> dict[str, Any]:
    located, detail = _locate(root, raw, "entrypoint")
    if located is None:
        return _entry(raw, "invalid", "", None, None, ("invalid",), detail)
    if not located.is_file() or located.is_symlink():
        return _entry(raw, "invalid", "", None, None, ("invalid",), "entrypoint is not a regular file")
    image, error = _load_image(located)
    if image is None:
        return _entry(raw, "invalid", "", None, None, ("invalid",), error or "not an ELF")
    return _classify(raw, image, target, root)


def check_entrypoints(root: Path, entrypoints: Sequence[str], arch: str, endian: str) -> dict[str, Any]:
    assert isinstance(root, Path) and endian in ("little", "big")
    spec = ARCHES.get(arch)
    if spec is None:
        raise ValueError(f"unknown architecture: {arch}")
    if not entrypoints or len(entrypoints) > MAX_ENTRIES:
        raise ValueError("entrypoint count is outside 1..256")
    resolved = root.resolve()
    if not resolved.is_dir():
        raise ValueError("root is not a directory")
    entries: list[dict[str, Any]] = []
    for index, raw in enumerate(entrypoints):
        assert index < MAX_ENTRIES and isinstance(raw, str)
        entries.append(_check_one(resolved, raw, (spec[1], spec[2], endian)))
    counts = {name: 0 for name in VERDICTS}
    for index, entry in enumerate(entries):
        assert index < MAX_ENTRIES and entry["verdict"] in counts
        counts[entry["verdict"]] += 1
    ok = bool(entries) and all(entry["verdict"] in OK_VERDICTS for entry in entries)
    return {
        "schema": SCHEMA, "arch": spec[0], "endian": endian, "root": str(resolved),
        "ok": ok, "checked": len(entries), "counts": counts, "entries": entries,
    }


def format_text(report: Mapping[str, Any]) -> str:
    counts, entries = report["counts"], report["entries"]
    assert isinstance(counts, dict) and isinstance(entries, list) and len(entries) <= MAX_ENTRIES
    lines = [
        f"schema={report['schema']} arch={report['arch']} endian={report['endian']} "
        f"checked={report['checked']} ok={report['ok']} static={counts['static']} "
        f"dynamic={counts['dynamic']} wrong_architecture={counts['wrong_architecture']} "
        f"missing_loader={counts['missing_loader']} invalid={counts['invalid']}"
    ]
    for index, entry in enumerate(entries):
        assert index < MAX_ENTRIES
        lines.append(
            f"{entry['verdict']} path={entry['path']} linkage={entry['linkage'] or '-'} "
            f"machine={entry['machine'] or '-'} interp={entry['interp'] or '-'} "
            f"detail={entry['detail'] or '-'}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        assert isinstance(args.out, Path)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    spec = ARCHES[str(args.arch)]
    endian = args.endian if args.endian in ("little", "big") else spec[3]
    try:
        report = check_entrypoints(args.root, args.entrypoints, str(args.arch), endian)
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _build_elf(
    ei_class: int, endian: str, machine: int, interp: str | None, e_type: int = ET_EXEC,
) -> bytes:
    assert ei_class in (ELFCLASS32, ELFCLASS64) and endian in ("little", "big")
    assert e_type in (ET_EXEC, ET_DYN) and 0 <= machine <= 0xFFFF
    encoded = b"" if interp is None else interp.encode("ascii") + b"\x00"
    assert len(encoded) <= MAX_INTERP
    elf64 = ei_class == ELFCLASS64
    ehsize, phentsize = (64, 56) if elf64 else (52, 32)
    entry = 0x400000 if elf64 else 0x10000
    phnum = 2 if encoded else 1
    interp_off = ehsize + phnum * phentsize
    total = interp_off + len(encoded) + 1
    mark = _mark(endian)
    header = struct.pack(
        mark + ("HHIQQQIHHHHHH" if elf64 else "HHIIIIIHHHHHH"),
        e_type, machine, EV_CURRENT, entry, ehsize, 0, 0, ehsize, phentsize, phnum, 0, 0, 0,
    )
    if elf64:
        load = struct.pack(mark + "IIQQQQQQ", PT_LOAD, 5, 0, entry, entry, total, total, 0x1000)
        extra = struct.pack(mark + "IIQQQQQQ", PT_INTERP, 4, interp_off, interp_off, interp_off, len(encoded), len(encoded), 1)
    else:
        load = struct.pack(mark + "IIIIIIII", PT_LOAD, 0, entry, entry, total, total, 5, 0x1000)
        extra = struct.pack(mark + "IIIIIIII", PT_INTERP, interp_off, interp_off, interp_off, len(encoded), len(encoded), 4, 1)
    ident = ELF_MAGIC + bytes((ei_class, ELFDATA2LSB if endian == "little" else ELFDATA2MSB, EV_CURRENT)) + bytes(9)
    blob = ident + header + load + (extra if encoded else b"") + encoded + b"\x90"
    assert len(ident) == 16 and len(header) + 16 == ehsize and len(blob) == total <= MAX_PREFIX
    return blob


def _write(path: Path, blob: bytes) -> None:
    assert len(blob) <= MAX_PREFIX
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob)
    path.chmod(0o644)


class _ReadFault:
    def __init__(self, real: Callable[[Path, int], bytes], fail_after: int) -> None:
        assert fail_after >= 0
        self._real, self._fail_after, self.calls = real, fail_after, 0

    def __call__(self, path: Path, size: int) -> bytes:
        assert 0 < size <= MAX_PREFIX and self.calls < 8
        self.calls += 1
        return b"" if self.calls > self._fail_after else self._real(path, size)


def _raise_read(path: Path, size: int) -> bytes:
    assert isinstance(path, Path) and 0 < size <= MAX_PREFIX
    raise OSError("injected")


def _rows(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    entries = report["entries"]
    assert isinstance(entries, list) and len(entries) <= MAX_ENTRIES
    found = {str(entry["path"]): entry for entry in entries}
    assert len(found) == len(entries)
    return found


def _dst_prepare(sysroot: Path) -> None:
    sysroot.mkdir(parents=True, exist_ok=True)
    blobs = {
        "bin/static": _build_elf(ELFCLASS64, "little", EM_AARCH64, None),
        "bin/pie": _build_elf(ELFCLASS64, "little", EM_AARCH64, None, ET_DYN),
        "bin/dynamic": _build_elf(ELFCLASS64, "little", EM_AARCH64, "/lib/ld.so"),
        "bin/missing": _build_elf(ELFCLASS64, "little", EM_AARCH64, "/lib/missing.so"),
        "bin/wrong": _build_elf(ELFCLASS64, "little", EM_X86_64, None),
        "bin/wrong-dyn": _build_elf(ELFCLASS64, "little", EM_X86_64, "/lib/ld.so"),
        "bin/both": _build_elf(ELFCLASS64, "little", EM_X86_64, "/lib/no-such.so"),
        "bin/bad": b"not-elf\n",
        "bin/i386": _build_elf(ELFCLASS32, "little", EM_386, None),
        "bin/s390x": _build_elf(ELFCLASS64, "big", EM_S390, None),
        "lib/ld-real.so": b"loader-marker\n",
    }
    for rel, blob in blobs.items():
        assert len(blobs) <= 16
        _write(sysroot / rel, blob)
    (sysroot / "lib" / "ld.so").symlink_to("ld-real.so")
    outside = sysroot.parent / "outside-bin"
    _write(outside, blobs["bin/static"])
    (sysroot / "bin" / "escape").symlink_to(outside.resolve())


def _dst_assert(sysroot: Path) -> None:
    report = check_entrypoints(sysroot, tuple(_EXPECTED), "aarch64", "little")
    assert report["ok"] is False and report["arch"] == "aarch64" and report["checked"] == len(_EXPECTED)
    rows = _rows(report)
    for path, (verdict, linkage, loader) in _EXPECTED.items():
        row = rows[path]
        assert row["verdict"] == verdict and row["linkage"] == linkage and row["loader_present"] is loader
    assert rows["bin/static"]["findings"] == [] and rows["bin/static"]["interp"] is None
    assert rows["bin/dynamic"]["interp"] == "/lib/ld.so" and rows["bin/missing"]["findings"] == ["missing_loader"]
    assert rows["bin/wrong"]["machine"] == "x86_64" and rows["bin/wrong"]["findings"] == ["wrong_architecture"]
    assert rows["bin/both"]["findings"] == ["wrong_architecture", "missing_loader"]
    assert rows["bin/pie"]["e_type"] == ET_DYN and rows["bin/bad"]["detail"] == "not an ELF"
    assert rows["bin/escape"]["verdict"] == "invalid" and "escapes" in rows["bin/escape"]["detail"]
    assert report["counts"]["static"] == 2 and report["counts"]["dynamic"] == 1
    assert report["counts"]["wrong_architecture"] == 3 and report["counts"]["missing_loader"] == 1
    native = check_entrypoints(sysroot, ("bin/i386",), "i386", "little")["entries"][0]
    assert native["verdict"] == "static" and native["ei_class"] == ELFCLASS32
    assert check_entrypoints(sysroot, ("bin/i386",), "x86_64", "little")["entries"][0]["verdict"] == "wrong_architecture"
    assert check_entrypoints(sysroot, ("bin/s390x",), "s390x", "big")["entries"][0]["verdict"] == "static"
    flipped = check_entrypoints(sysroot, ("bin/s390x",), "s390x", "little")["entries"][0]
    assert flipped["verdict"] == "wrong_architecture" and flipped["machine"] == "s390x"
    clean = check_entrypoints(sysroot, ("bin/static", "bin/dynamic", "bin/pie"), "aarch64", "little")
    assert clean["ok"] is True and canon(clean) == canon(
        check_entrypoints(sysroot, ("bin/static", "bin/dynamic", "bin/pie"), "aarch64", "little")
    )
    assert (sysroot / "lib" / "ld-real.so").read_bytes() == b"loader-marker\n"
    assert (sysroot / "bin" / "static").stat().st_mode & 0o111 == 0


def _dst_faults(root: Path) -> None:
    sysroot = root / "sys"
    _write(sysroot / "bin" / "static", _build_elf(ELFCLASS64, "little", EM_AARCH64, None))
    fault = _ReadFault(_read_prefix, 1)
    with patch(f"{__name__}._read_prefix", fault):
        truncated = check_entrypoints(sysroot, ("bin/static",), "aarch64", "little")
    assert fault.calls == 2 and truncated["entries"][0]["detail"] == "truncated program headers"
    with patch(f"{__name__}._read_prefix", _raise_read):
        broken = check_entrypoints(sysroot, ("bin/static",), "aarch64", "little")
    assert broken["entries"][0]["verdict"] == "invalid" and broken["entries"][0]["detail"] == "OSError"
    assert check_entrypoints(sysroot, ("bin/static",), "aarch64", "little")["ok"] is True
    outside = root / "ld.so"
    _write(outside, b"loader-marker\n")
    (sysroot / "lib").mkdir(parents=True, exist_ok=True)
    (sysroot / "lib" / "ld.so").symlink_to(outside.resolve())
    _write(sysroot / "bin" / "dyn", _build_elf(ELFCLASS64, "little", EM_AARCH64, "/lib/ld.so"))
    escaped = check_entrypoints(sysroot, ("bin/dyn",), "aarch64", "little")["entries"][0]
    assert escaped["verdict"] == "missing_loader" and "escapes" in escaped["detail"]


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    for flag in ("--json", "--strict", "--out", "--arch", "--root", "--endian"):
        assert flag in output
    code, output, errors = _capture(("--arch", "aarch64", "--root", str(root / "missing"), "bin/static"))
    assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(("--arch", "not-a-real-arch", "--root", str(root), "bin/static"))
    assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(("--arch", "aarch64", "--endian", "mixed", "--root", str(root), "bin/static"))
    assert code == 2 and output == "" and "error:" in errors
    extra = [f"bin/{index}" for index in range(MAX_ENTRIES + 1)]
    code, output, errors = _capture(("--arch", "aarch64", "--root", str(root), *extra))
    assert code == 2 and output == "" and "error:" in errors
    selected = ("--arch", "linux/arm64", "--root", str(root), "--json", "bin/static", "bin/dynamic")
    code, output, errors = _capture(selected)
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"] is True
    target = root / "nested" / "report.json"
    code, output, errors = _capture((*selected, "--out", str(target)))
    assert code == 0 and output == "" and target.read_text(encoding="utf-8") == canon(report) + "\n"
    text_args = ("--arch", "aarch64", "--root", str(root), "bin/static", "bin/missing", "bin/wrong")
    code, text, errors = _capture(text_args)
    assert code == 0 and errors == "" and "\nstatic " in f"\n{text}"
    assert "\nmissing_loader " in f"\n{text}" and "\nwrong_architecture " in f"\n{text}"
    assert _capture(("--strict", *text_args))[0] == 1
    code, output, errors = _capture(("--arch", "s390x", "--root", str(root), "--json", "--strict", "bin/s390x"))
    assert code == 0 and errors == "" and json.loads(output)["entries"][0]["verdict"] == "static"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    sysroot = root / "matrix" / "root"
    _dst_prepare(sysroot)
    _dst_assert(sysroot)
    _dst_faults(root / "faults")
    _dst_cli(sysroot)
    args = build_parser().parse_args(("--arch", "amd64", "--root", str(sysroot), "bin/static"))
    assert args.arch == "x86_64" and args.root == Path(str(sysroot))
    assert args.endian is None and args.out is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
