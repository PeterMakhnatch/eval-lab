import asyncio
import gzip
import hashlib
import io
import os
import posixpath
import re
import shlex
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from harbor.environments.base import BaseEnvironment

from mixswarm import box, patches

ROOTS = ("tmp", "var/tmp", "root", "home")
SKIPS = (
    *("__pycache__", "*.pyc", ".cache", ".pytest_cache", "node_modules"),
    *("pip-cache", ".pip-cache", "uv-cache", ".uv-cache"),
)
UPLOAD = "/opt/mixswarm-start.files"
ENTRIES_MAX, CONTENT_BYTES_MAX = 2_000, 64 << 20
ARCHIVE_BYTES_MAX = 96 << 20
NAME_BYTES_MAX = 4096
MARK = f'set -e; umask 077; t={patches.START}; test ! -e "$t/mark"; : > "$t/mark"'
FIND = """cd / && real=$(readlink -f "$c") && [ -f "$t/mark" ] || exit 3
set --
for r in $roots; do if [ -d "$r" ] && [ ! -L "$r" ]; then set -- "$@" "$r"; fi; done
[ "$#" -gt 0 ] || exit 3
find "$@" \\( -samefile "$real" -o -samefile "$t" @SKIPS@ \\) -prune -o \\
  -cnewer "$t/mark" \\( -type f -o -type l -o -type d \\) \\
  -fprint0 "$t/$n.list" -printf "%y %s\\n" > "$t/$n.sizes" 2>/dev/null
looked=$?; files=0; folders=0; bytes=0
"""
PACK = """while read -r kind size; do
  if [ "$kind" = d ]; then folders=$((folders + 1))
  else files=$((files + 1)); bytes=$((bytes + size)); fi
done < "$t/$n.sizes"
code=0; : > "$t/$n.files"; : > "$t/$n.errors"
if [ "$files" -le "$entries" ] && [ "$folders" -le "$entries" ] && [ "$bytes" -le "$room" ]; then
  LC_ALL=C tar --null --no-recursion --hard-dereference --ignore-failed-read --numeric-owner \\
    -C / -T "$t/$n.list" -czf - 2> "$t/$n.errors" | head -c "$most" > "$t/$n.files"
  code=${PIPESTATUS[0]}
fi
size=$(wc -c < "$t/$n.files"); torn=$(grep -cE "Read error|padding with zeros" "$t/$n.errors")
printf "\\ntar said:\\n"; head -c 1000 "$t/$n.errors"
printf "\\n%s %s %s %s %s %s %s" "$looked" "$code" "$files" "$folders" "$bytes" "$size" "$torn"
"""
BROKEN = (
    *(OSError, EOFError, zlib.error, tarfile.TarError, ValueError),
    *(RecursionError, OverflowError, IndexError),
)


@dataclass(frozen=True)
class Pack:
    data: bytes
    files: int
    folders: int
    content: int
    names: tuple[str, ...]
    left_out: tuple[str, ...]


@dataclass(frozen=True)
class StartFiles:
    name: str
    size: int
    sha256: str
    pack: Pack

    def as_dict(self) -> dict:
        return {"name": self.name, "bytes": self.size, "sha256": self.sha256}


def under(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == root or path.startswith(f"{root}/") for root in roots)


def through_links(members: list[tarfile.TarInfo]) -> frozenset[str]:
    found, last = set(), ""
    for member in sorted(members, key=lambda member: member.name.replace("/", "\0")):
        if last and member.name.startswith(f"{last}/"):
            found.add(member.name)
        elif member.issym():
            last = member.name
    return frozenset(found)


def name_fault(member: tarfile.TarInfo) -> str:
    names = [os.fsencode(name) for name in (member.name, member.linkname)]
    if any(len(name) > NAME_BYTES_MAX or b"\0" in name for name in names):
        return f"its name or its link is above {NAME_BYTES_MAX} bytes or has a zero byte"
    return ""


def unsafe(member: tarfile.TarInfo, hidden: frozenset[str]) -> str:
    if member.size < 0:
        return "its size is below 0"
    if member.issparse():
        return "it is a sparse file"
    if {"", ".", ".."} & set(member.name.split("/")) or not under(member.name, ROOTS):
        return "its path is not under the fixed folders"
    if member.name in hidden:
        return "its path goes through a link"
    if member.name in ROOTS and not member.isdir():
        return "it takes the place of a fixed folder"
    if member.issym():
        folder = posixpath.dirname(f"/{member.name}")
        target = posixpath.normpath(posixpath.join(folder, member.linkname))
        if not under(target.lstrip("/"), ROOTS):
            return "its link goes out of the fixed folders"
        return ""
    return "" if member.isfile() or member.isdir() else "it is not a file, a folder or a link"


def unpacked(data: bytes) -> bytes:
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        found = stream.read(ARCHIVE_BYTES_MAX + 1)
    if len(found) > ARCHIVE_BYTES_MAX:
        raise ValueError(f"it is above {ARCHIVE_BYTES_MAX} bytes")
    return found


def plain(member: tarfile.TarInfo) -> tarfile.TarInfo:
    made = tarfile.TarInfo(member.name)
    made.mode, made.mtime = member.mode & 0o7777, max(0, int(member.mtime))
    made.uid, made.gid = member.uid, member.gid
    if member.issym():
        made.type, made.linkname = tarfile.SYMTYPE, member.linkname
    elif member.isdir():
        made.type = tarfile.DIRTYPE
    else:
        made.size = member.size
    return made


def read_members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members: list[tarfile.TarInfo] = []
    for member in archive:
        members.append(member)
        if archive.pax_headers:
            raise ValueError("it has global headers")
        if len(members) > 2 * ENTRIES_MAX:
            raise ValueError(f"it has more than {2 * ENTRIES_MAX} members")
    if len({member.name for member in members}) != len(members):
        raise ValueError("it has 2 members with 1 name")
    return members


def check_room(members: list[tarfile.TarInfo]) -> tuple[int, int, int]:
    folders = sum(member.isdir() for member in members)
    files = len(members) - folders
    sizes = [member.size for member in members if member.isfile()]
    if min(sizes, default=0) < 0:
        raise ValueError("it has a file of less than 0 bytes")
    content = sum(sizes)
    if files > ENTRIES_MAX or folders > ENTRIES_MAX or content > CONTENT_BYTES_MAX:
        raise ValueError(f"it has {files} files, {folders} folders and {content} bytes")
    return files, folders, content


def safe_members(
    archive: tarfile.TarFile, strict: bool
) -> tuple[list[tarfile.TarInfo], tuple[str, ...]]:
    members = read_members(archive)
    faults = {member.name: name_fault(member) for member in members}
    hidden = through_links([member for member in members if not faults[member.name]])
    kept, left_out = [], []
    for member in members:
        why = faults[member.name] or unsafe(member, hidden)
        if why and strict:
            raise ValueError(f"the member {member.name[:200]!r} is refused: {why}")
        if why:
            left_out.append(member.name)
        else:
            kept.append(member)
    return kept, tuple(left_out)


def checked(data: bytes, strict: bool) -> Pack:
    source, buffer = io.BytesIO(unpacked(data)), io.BytesIO()
    with tarfile.open(fileobj=source, mode="r:") as archive:
        kept, left_out = safe_members(archive, strict)
        files, folders, content = check_room(kept)
        with (
            gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=1, mtime=0) as stream,
            tarfile.open(fileobj=stream, mode="w", format=tarfile.GNU_FORMAT) as target,
        ):
            for member in kept:
                body = archive.extractfile(member) if member.isfile() else None
                target.addfile(plain(member), body)
    names = tuple(member.name for member in kept)
    return Pack(buffer.getvalue(), files, folders, content, names, left_out)


def read_start_files(path: str, start_patch: bool) -> StartFiles | None:
    if not path:
        return None
    if not start_patch:
        raise ValueError("start_files needs start_patch")
    file = Path(path)
    if not file.is_file():
        raise ValueError(f"start_files needs a file, {file.name!r} is none")
    if file.stat().st_size > ARCHIVE_BYTES_MAX:
        raise ValueError(f"start_files is above {ARCHIVE_BYTES_MAX} bytes")
    data = file.read_bytes()
    try:
        pack = checked(data, strict=True)
    except BROKEN as error:
        raise ValueError(f"start_files is not usable: {error}") from error
    return StartFiles(file.name, len(data), hashlib.sha256(data).hexdigest(), pack)


def mark_command() -> str:
    return patches.limited(MARK)


def take_command(checkout: str, name: str) -> str:
    assert re.fullmatch(r"[a-z0-9]+-[0-9]+", name), name
    head = f"c={shlex.quote(patches.whole(checkout))}; t={patches.START}; n={name}; umask 077\n"
    head += f"entries={ENTRIES_MAX}; room={CONTENT_BYTES_MAX}; most={ARCHIVE_BYTES_MAX + 1}\n"
    head += f'roots="{" ".join(ROOTS)}"\n'
    skips = " ".join(f"-o -name {shlex.quote(skip)}" for skip in SKIPS)
    return patches.limited(f"{head}{FIND.replace('@SKIPS@', skips)}{PACK}")


def clean_command(name: str) -> str:
    return " ".join(
        [
            "rm -f",
            *(f"{patches.START}/{name}.{end}" for end in ("list", "sizes", "files", "errors")),
        ]
    )


def restore_command() -> str:
    return patches.limited(f"tar --numeric-owner -xpzf {UPLOAD} -C / 2>&1")


async def mark(environment: BaseEnvironment) -> None:
    await box.ask(environment, mark_command(), patches.GIT_TIMEOUT_SEC, user="root")


def problem_text(changed: bool, left_out: int, gone: int, warnings: str) -> str:
    texts = [
        "a file changed or could not be read during the copy" if changed else "",
        f"{left_out} unsafe members (links that go out, for example) are left out"
        if left_out
        else "",
        f"{gone} files or folders went away before the copy or could not be read" if gone else "",
        f"tar said: {warnings[:300]}" if warnings else "",
    ]
    return "; ".join(text for text in texts if text)


async def collect(environment: BaseEnvironment, checkout: str, name: str) -> tuple[dict, bytes]:
    said = await box.ask(
        environment, take_command(checkout, name), patches.GIT_TIMEOUT_SEC, user="root"
    )
    looked, code, files, folders, content, size, torn = (int(word) for word in said.split()[-7:])
    warnings = said.partition("tar said:\n")[2].rpartition("\n")[0].strip()
    found: dict = {"count": files, "folders": folders, "content_bytes": content}
    if files > ENTRIES_MAX or folders > ENTRIES_MAX or content > CONTENT_BYTES_MAX:
        limits = f"{ENTRIES_MAX} files, {ENTRIES_MAX} folders or {CONTENT_BYTES_MAX} bytes"
        return {**found, "problem": f"not saved: above {limits}"}, b""
    if looked not in (0, 1) or code not in (0, 1) or size > ARCHIVE_BYTES_MAX:
        raise box.BoxError(f"find ended with {looked} and tar with {code} at {size} bytes")
    if torn:
        raise box.BoxError(f"tar did not read {torn} files to their end: {warnings[:200]}")
    data = await box.fetch(environment, size, f"{patches.START}/{name}.files")
    try:
        pack = checked(data, strict=False)
    except BROKEN as error:
        raise box.BoxError(f"the archive is not usable: {error}") from error
    left_out = len(pack.left_out)
    gone = max(0, files + folders - len(pack.names) - left_out)
    found = {"count": pack.files, "folders": pack.folders, "content_bytes": pack.content}
    found |= {"bytes": len(pack.data), "sha256": hashlib.sha256(pack.data).hexdigest()}
    problem = problem_text(bool(looked or code), left_out, gone, warnings)
    return {**found, "left_out": left_out, "problem": problem}, pack.data


async def clean(environment: BaseEnvironment, name: str) -> str:
    try:
        command, seconds = clean_command(name), box.QUEUE_TIMEOUT_SEC
        await box.ask(environment, command, seconds, user="root")
    except Exception as error:
        return f"the cleanup failed: {type(error).__name__}: {str(error)[:100]}"
    return ""


async def take(environment: BaseEnvironment, checkout: str, name: str) -> tuple[dict, bytes]:
    try:
        found, data = await collect(environment, checkout, name)
    except asyncio.CancelledError:
        await clean(environment, name)
        raise
    except Exception as error:
        trouble = await clean(environment, name)
        if not trouble:
            raise
        why = f"{type(error).__name__}: {str(error)[:120]}"
        raise box.BoxError(f"{why}; {trouble}") from error
    trouble = await clean(environment, name)
    texts = (found["problem"], trouble)
    return {**found, "problem": "; ".join(text for text in texts if text)}, data


async def restore(environment: BaseEnvironment, checkout: str, start: StartFiles) -> None:
    own = (patches.whole(checkout).strip("/"),)
    inside = [name for name in start.pack.names if under(name, own)]
    if inside:
        raise box.BoxError(f"start_files has {inside[0][:200]!r}, which is in the checkout")
    try:
        with tempfile.TemporaryDirectory(prefix="mixswarm-") as folder:
            source = Path(folder) / "start.files"
            source.write_bytes(start.pack.data)
            await box.bounded(environment.upload_file(source, UPLOAD), "upload")
        await box.ask(environment, restore_command(), patches.GIT_TIMEOUT_SEC, user="root")
    finally:
        await environment.exec(f"rm -f {UPLOAD}", user="root", timeout_sec=box.QUEUE_TIMEOUT_SEC)
