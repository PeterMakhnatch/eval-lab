import hashlib
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

from harbor.environments.base import BaseEnvironment

from mixswarm import box

START = "/opt/mixswarm-start"
UPLOAD = "/opt/mixswarm-start.patch"
PATCH_BYTES_MAX = 8 << 20
GIT_TIMEOUT_SEC = 150
EXACT = "* -text !eol -filter -ident !working-tree-encoding"
PRIVATE_GIT = f"""set -e; umask 077; t={START}
export HOME="$t" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_INDEX_FILE="$t/index"
keep() {{ git --git-dir="$t/git" --work-tree="$c" "$@"; }}
"""
KEEP_START = (
    f"""real=$(readlink -f "$c"); home=$(readlink -f "$(dirname "$t")")/$(basename "$t")
case "$home/" in "$real"/*) echo "$home is inside the checkout $real"; exit 3;; esac
mkdir "$t"; cd "$c"
git init -q --bare "$t/git"; git --git-dir="$t/git" config core.bare false
mkdir -p "$t/git/info"; echo "{EXACT}" > "$t/git/info/attributes"
"""
    + """own() { git --git-dir="$c/.git" "$@"; }
if head=$(own rev-parse -q --verify "HEAD^{tree}" 2>/dev/null); then
  readlink -f "$(own rev-parse --git-path objects)" > "$t/git/objects/info/alternates"
  exclude=$(own rev-parse --git-path info/exclude)
  if [ -f "$exclude" ]; then cp "$exclude" "$t/git/info/exclude"; fi
  keep read-tree "$head"
fi
keep add -A .
keep write-tree > "$t/tree"
start=$(keep -c user.name=start -c user.email=start@localhost commit-tree -m start "$(cat "$t/tree")")
keep update-ref refs/heads/start "$start"
keep repack -a -d -q
rm -f "$t/git/objects/info/alternates"
keep diff --cached --quiet "$(cat "$t/tree")"
"""
)
SAVE_PATCH = """cd "$c"; export GIT_INDEX_FILE="$t/$n.index"; cp "$t/index" "$GIT_INDEX_FILE"
code=0; keep add -A --ignore-errors . 2>/dev/null || code=$?
keep diff --cached --binary --no-ext-diff --no-textconv --no-color "$(cat "$t/tree")" \\
  | head -c "$most" > "$t/$n.patch"
made=${PIPESTATUS[0]}
printf "\\n%s %s %s" "$code" "$made" "$(wc -c < "$t/$n.patch")"
"""
APPLY_PATCH = f"""t=$(mktemp -d) || exit 1
export HOME="$t" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
git init -q --bare "$t/git" && git --git-dir="$t/git" config core.bare false \\
  && mkdir -p "$t/git/info" && echo "{EXACT}" > "$t/git/info/attributes" \\
  && git --git-dir="$t/git" --work-tree=. apply --whitespace=nowarn {UPLOAD}
code=$?; rm -rf "$t"; exit "$code"
"""


@dataclass(frozen=True)
class StartPatch:
    name: str
    data: bytes

    def as_dict(self) -> dict:
        digest = hashlib.sha256(self.data).hexdigest()
        return {"name": self.name, "bytes": len(self.data), "sha256": digest}


def read_start_patch(path: str) -> StartPatch | None:
    if not path:
        return None
    file = Path(path)
    if not file.is_file():
        raise ValueError(f"start_patch needs a file, {file.name!r} is none")
    data = file.read_bytes()
    if len(data) > PATCH_BYTES_MAX:
        raise ValueError(f"start_patch is above {PATCH_BYTES_MAX} bytes")
    return StartPatch(file.name, data)


def whole(checkout: str) -> str:
    if not checkout.startswith("/") or not Path(checkout).name:
        raise box.BoxError(f"the start directory {checkout!r} is not a checkout")
    return checkout


def limited(script: str) -> str:
    return f"timeout -k 5 120 bash -c {shlex.quote(script)}"


def start_command(checkout: str) -> str:
    return limited(f"c={shlex.quote(whole(checkout))}; {PRIVATE_GIT}{KEEP_START}")


def patch_command(checkout: str, name: str) -> str:
    assert re.fullmatch(r"[a-z0-9]+-[0-9]+", name), name
    head = f"c={shlex.quote(whole(checkout))}; n={name}; most={PATCH_BYTES_MAX + 1}; "
    return limited(f"{head}{PRIVATE_GIT}{SAVE_PATCH}")


def clean_command(name: str) -> str:
    return f"rm -f {START}/{name}.index {START}/{name}.patch"


def apply_command(checkout: str) -> str:
    return limited(f"cd {shlex.quote(whole(checkout))} && {{ {APPLY_PATCH}}} 2>&1")


async def keep_start(environment: BaseEnvironment, checkout: str) -> None:
    await box.ask(environment, f"{start_command(checkout)} 2>&1", GIT_TIMEOUT_SEC, user="root")


async def make_patch(environment: BaseEnvironment, checkout: str, name: str) -> tuple[bytes, str]:
    try:
        said = await box.ask(
            environment, patch_command(checkout, name), GIT_TIMEOUT_SEC, user="root"
        )
        code, made, size = (int(word) for word in said.split()[-3:])
        if size > PATCH_BYTES_MAX:
            raise box.BoxError(f"the patch is above {PATCH_BYTES_MAX} bytes")
        if code not in (0, 1) or made:
            raise box.BoxError(f"git add ended with {code} and git diff with {made}")
        data = await box.fetch(environment, size, f"{START}/{name}.patch")
        return data, "git could not read each file" if code else ""
    finally:
        await environment.exec(clean_command(name), user="root", timeout_sec=box.QUEUE_TIMEOUT_SEC)


async def apply(environment: BaseEnvironment, checkout: str, patch: StartPatch) -> None:
    if not patch.data.strip():
        return
    try:
        with tempfile.TemporaryDirectory(prefix="mixswarm-") as folder:
            source = Path(folder) / "start.patch"
            source.write_bytes(patch.data)
            await box.bounded(environment.upload_file(source, UPLOAD), "upload")
        readable = f"chmod 644 {UPLOAD}"
        await box.ask(environment, readable, box.QUEUE_TIMEOUT_SEC, user="root")
        await box.ask(environment, apply_command(checkout), GIT_TIMEOUT_SEC)
    finally:
        await environment.exec(f"rm -f {UPLOAD}", user="root", timeout_sec=box.QUEUE_TIMEOUT_SEC)
