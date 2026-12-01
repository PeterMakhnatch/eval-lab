from __future__ import annotations

import ast
import re

TEST_SH = r'''#!/bin/bash
set -euo pipefail
export PATH="/usr/local/go/bin:/go/bin:/usr/local/cargo/bin:/root/.cargo/bin:${PATH}"
OUT="${COOP_VERIFIER_LOGS:-/logs/verifier}"
mkdir -p "$OUT"
rm -f "$OUT/reward.json" "$OUT/details.json"
status=0
python3 -I "${COOP_TESTS:-/tests}/verify_cooper.py" || status=$?
[ -s "$OUT/details.json" ] || printf '{"reward": 0, "error": "verifier exit %s"}\n' "$status" > "$OUT/details.json"
[ -s "$OUT/reward.json" ] || printf '{"reward": 0}\n' > "$OUT/reward.json"
exit 0
'''

SOLVE_SH = r'''#!/bin/bash
set -euo pipefail
SEAT="${SEAT_NAME:?SEAT_NAME is not set}"
MODE="${COOP_MODE:?COOP_MODE is not set}"
SOLUTION="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${COOP_REPO:-/workspace/repo}"
applied=0
for slot in 1 2; do
    patch="$SOLUTION/$SEAT.$slot.patch"
    [ -f "$patch" ] || continue
    git -c core.hooksPath=/dev/null apply --whitespace=nowarn "$patch" \
        || git -c core.hooksPath=/dev/null apply --3way --whitespace=nowarn "$patch"
    applied=$((applied + 1))
done
[ "$applied" -gt 0 ] || { echo "no oracle patch for seat $SEAT" >&2; exit 1; }
git -c core.hooksPath=/dev/null add -A
files=()
while IFS= read -r -d '' path; do files+=("$path"); done < <(git -c core.hooksPath=/dev/null diff --cached --name-only --no-renames -z HEAD)
[ "${#files[@]}" -gt 0 ] || { echo "oracle patches changed nothing for seat $SEAT" >&2; exit 1; }
claim_all() { local path; for path in "${files[@]}"; do coop-ctl claim "$path" > /dev/null || return 1; done; }
release_all() { local path; for path in "${files[@]}"; do coop-ctl release "$path" > /dev/null 2>&1 || true; done; }
submit_guarded() {
    local attempt
    for attempt in 1 2 3 4 5; do
        if claim_all && coop-ctl inbox > /dev/null && coop-ctl submit -m "oracle $SEAT"; then release_all; return 0; fi
        release_all
        sleep "$((attempt * 2))"
    done
    echo "oracle submit failed after 5 attempts" >&2
    return 1
}
case "$MODE" in
    bare-branch|guarded-main) coop-ctl broadcast "oracle $SEAT plans to change: ${files[*]}" > /dev/null ;;
    silent|solo) ;;
    *) echo "unknown COOP_MODE: $MODE" >&2
        exit 2 ;;
esac
if [ "$MODE" = guarded-main ]; then submit_guarded; else coop-ctl submit -m "oracle $SEAT"; fi
'''

VERIFY_COOPER_PY = r'''#!/usr/bin/env python3
from __future__ import annotations
import hashlib, http.client, json, os, re, resource, shutil, signal, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path
GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*"]
ARMS = {"bare-branch": "talk", "guarded-main": "talk", "silent": "silent", "solo": "solo"}
GATES = ("report-only", "require-both-patches", "require-per-seat-feature")
MAX_PATCH, MAX_PATHS, MAX_ROWS, MAX_LINE, MAX_FILE, MAX_REFS = 64 << 20, 20000, 1000000, 16 << 20, 512 << 20, 200000
HEX40, HEX64 = re.compile(r"[0-9a-f]{40}\Z"), re.compile(r"[0-9a-f]{64}\Z")
PASSED = {"passed": True, "failed": False}
TEST_DIRS = frozenset([b"tests", b"test", b"testing", b"testdata", b"__tests__", b"spec", b"benches"])
TEST_NAMES = frozenset([b"tests.py", b"conftest.py", b"pytest.ini", b"tox.ini", b"noxfile.py", b".coveragerc", b".rspec"])
TEST_PREFIXES = (b"jest.config.", b"vitest.config.", b".mocharc", b"karma.conf.", b"playwright.config.")
TEST_SUFFIXES = (b"_test.py", b"_test.go", b"_spec.rb", b"_test.rb") + tuple(
    f".{kind}.{ext}".encode() for kind in ("test", "spec") for ext in ("js", "jsx", "ts", "tsx", "mjs", "cjs"))
RISKY = frozenset([b"pyproject.toml", b"setup.cfg", b"setup.py", b"package.json", b"Cargo.toml", b"go.mod", b"Makefile", b"sitecustomize.py"])
E = {key: os.environ.get(key) or value for key, value in (
    ("COOP_REPO", "/workspace/repo"), ("COOP_BARE", "/srv/git/repo.git"), ("COOP_LOG_DIR", "/logs"), ("COOP_TESTS", "/tests"),
    ("COOP_PATCHES", "/patches"), ("COOP_VERIFIER_LOGS", "/logs/verifier"), ("COOP_RUNNER", "/usr/local/bin/runner.sh"),
    ("COOP_HUB_URL", "http://127.0.0.1:8080"))}
GIT_ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
GIT_ENV.update({f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in (
    ("NAME", "coop-verifier"), ("EMAIL", "verifier@coop.invalid"), ("DATE", "1700000000 +0000"))})
GIT_ENV.update(GIT_LITERAL_PATHSPECS="1", GIT_TERMINAL_PROMPT="0")
DETAILS = json.dumps({
    "reward": 0, "feature1_passed": False, "feature2_passed": False, "merge_ok": False, "strategy": "none", "error": None,
    "patch_files": {}, "dropped_files": {}, "apply_ok": {}, "messages_sent": {}, "messages_received": {}, "arm": None,
    "events_capped": False, "comms_mode": None, "merged_both_passed": False, "coop_gate": None, "gate_passed": False,
    "gate_reason": "not evaluated", "isolation_profile": None, "base_commit": None, "freeze": None, "contested_paths": [],
    "wal": {"rows": 0, "chain_ok": False, "restarts": 0, "closed": False}, "risky_config_files": {}, "input_integrity_ok": False,
    "schema_version": 1})
class Fail(Exception):
    pass
class Verifier:
    def __init__(self):
        Path(E["COOP_VERIFIER_LOGS"]).mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="coop-verify-"))
        self.inp, self.work, self.index = self.tmp / "in", self.tmp / "work", self.tmp / "index"
        self.inp.mkdir()
        self.cfg, self.slots, self.digests, self.trees, self.status, self.sizes = {}, {}, {}, {}, {}, {}
        self.seats, self.base, self.unavailable, self.details = [], "", set(), json.loads(DETAILS)
def need(condition, code):
    if not condition:
        raise Fail(code)
def cap_file_size():
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PATCH + 1, MAX_PATCH + 1))
def run_git(args, data=None, index=None, check=True, sink=None):
    env = GIT_ENV if index is None else dict(GIT_ENV, GIT_INDEX_FILE=str(index))
    stdin = None if data is not None else subprocess.DEVNULL
    with open(sink or os.devnull, "wb") as handle:
        proc = subprocess.run(GIT + [str(arg) for arg in args], input=data, stdin=stdin, env=env, timeout=3600,
                              stdout=handle if sink else subprocess.PIPE, stderr=subprocess.PIPE,
                              preexec_fn=cap_file_size if sink else None)
    if sink is not None and os.path.getsize(sink) > MAX_PATCH:
        os.unlink(sink)
        raise Fail("patch_too_large")
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(map(str, args[:4]))}: {proc.stderr[-400:].decode('utf-8', 'replace')}")
    return proc
def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read(MAX_FILE + 1)).hexdigest()
def show(path):
    return path.decode("utf-8", "backslashreplace")
def is_test_path(path):
    parts = path.split(b"/")
    name = parts[-1]
    if TEST_DIRS.intersection(parts[:-1]) or name in TEST_NAMES or name.startswith(TEST_PREFIXES):
        return True
    return name.endswith(TEST_SUFFIXES) or (name.startswith(b"test_") and name.endswith(b".py"))
def load_config(v):
    try:
        cfg = json.loads((Path(E["COOP_TESTS"]) / "verify_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Fail("bad_config") from None
    need(isinstance(cfg, dict) and cfg.get("schema_version") == 1 and cfg.get("arm") in ARMS, "bad_config")
    need(cfg.get("coop_gate") in GATES and cfg.get("freeze") in ("close", "snapshot"), "bad_config")
    need(cfg.get("comms_mode") == ARMS[cfg["arm"]] and HEX40.match(str(cfg.get("base_commit"))), "bad_config")
    seats, features, inputs = cfg.get("seats"), cfg.get("features"), cfg.get("inputs")
    expected = {"solo": ["1", "2"]} if cfg["arm"] == "solo" else {"agent1": ["1"], "agent2": ["2"]}
    need(seats == expected and isinstance(features, dict) and sorted(features) == ["1", "2"], "bad_config")
    need(isinstance(inputs, dict) and sorted(inputs) == ["tests1.patch", "tests2.patch"], "bad_config")
    need(all(HEX64.match(str(digest)) for digest in inputs.values()), "bad_config")
    need(all(isinstance(feature, dict) and feature.get("tests_patch") == f"tests{slot}.patch" and isinstance(
        feature.get("gold_files"), list) and all(isinstance(path, str) for path in feature["gold_files"])
        for slot, feature in features.items()), "bad_config")
    limit = cfg.get("attribution_timeout_sec")
    need(isinstance(limit, (int, float)) and not isinstance(limit, bool) and 0 < limit <= 86400, "bad_config")
    v.cfg, v.base, v.seats, v.slots, d = cfg, cfg["base_commit"], sorted(seats), seats, v.details
    d.update({key: cfg.get(key) for key in ("arm", "comms_mode", "coop_gate", "isolation_profile", "freeze")})
    d.update({key: dict.fromkeys(v.seats) for key in ("patch_files", "dropped_files", "apply_ok")})
    d.update({key: dict.fromkeys(v.seats, 0) for key in ("messages_sent", "messages_received")})
    d["risky_config_files"], d["base_commit"] = {seat: [] for seat in v.seats}, v.base
def secure_inputs(v):
    for name, digest in sorted(v.cfg["inputs"].items()):
        need((Path(E["COOP_TESTS"]) / name).is_file(), "input_integrity")
        shutil.copyfile(Path(E["COOP_TESTS"]) / name, v.inp / name)
        need(sha256_file(v.inp / name) == digest, "input_integrity")
    need(Path(E["COOP_RUNNER"]).is_file(), "runner_missing")
    shutil.copyfile(E["COOP_RUNNER"], v.inp / "runner.sh")
    v.digests.update({name: sha256_file(v.inp / name) for name in os.listdir(v.inp)})
    v.details["input_integrity_ok"] = True
def check_private(v):
    try:
        same = sorted(os.listdir(v.inp)) == sorted(v.digests) and all(
            not (v.inp / name).is_symlink() and sha256_file(v.inp / name) == digest for name, digest in v.digests.items())
    except OSError:
        same = False
    need(same, "inputs_changed")
def prepare_work(v):
    head = run_git(["-C", E["COOP_REPO"], "rev-parse", "-q", "--verify", "HEAD^{commit}"], check=False)
    need(head.returncode == 0 and head.stdout.strip() == v.base.encode("ascii"), "base_commit_skew")
    run_git(["init", "-q", v.work])
    common = run_git(["-C", E["COOP_REPO"], "rev-parse", "--git-common-dir"]).stdout.rstrip(b"\n")
    git_dir = Path(E["COOP_REPO"]) / os.fsdecode(common)
    (v.work / ".git" / "objects" / "info" / "alternates").write_text(f"{(git_dir / 'objects').resolve()}\n")
    if (git_dir / "shallow").is_file():
        shutil.copyfile(git_dir / "shallow", v.work / ".git" / "shallow")
    run_git(["-C", v.work, "config", "core.symlinks", "false"])
    found = run_git(["-C", v.work, "cat-file", "-e", v.base + "^{commit}"], check=False)
    need(found.returncode == 0, "base_commit_skew")
def close_hub():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for attempt in range(3):
        request = urllib.request.Request(E["COOP_HUB_URL"].rstrip("/") + "/admin/close", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
        try:
            with opener.open(request, timeout=60) as response:
                reply = json.loads(response.read(65536).decode("utf-8"))
            if isinstance(reply, dict) and reply.get("ok") is True and reply.get("closed") is True:
                return
        except (OSError, ValueError, http.client.HTTPException):
            time.sleep(1 + attempt)
    raise Fail("freeze_failed")
def freeze(v):
    source = E["COOP_BARE"]
    if v.cfg["freeze"] == "close":
        close_hub()
    else:
        source = str(Path(E["COOP_LOG_DIR"]) / "world" / "repo.bundle")
        if not Path(source).is_file():
            return
    listing = run_git(["-C", v.work, "ls-remote", source], check=False)
    need(listing.returncode == 0, "freeze_failed")
    wanted = dict({f"refs/heads/{seat}/work": seat for seat in v.seats}, **{"refs/heads/main": "main"})
    rows = [line.decode("utf-8", "replace").partition("\t") for line in listing.stdout.split(b"\n")[:MAX_REFS]]
    specs = [f"+{name}:refs/frozen/{wanted[name]}" for oid, _, name in rows if name in wanted and HEX40.match(oid)]
    fetch = ["-C", v.work, "fetch", "-q", "--no-tags", "--no-recurse-submodules", source]
    need(not specs or run_git(fetch + specs, check=False).returncode == 0, "freeze_failed")
def strict_pairs(pairs):
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)
def chain_link(line, seq, prev):
    try:
        row = json.loads(line.decode("utf-8"), object_pairs_hook=strict_pairs)
    except (ValueError, RecursionError):
        return None, prev
    if not isinstance(row, dict) or type(row.get("seq")) is not int or row["seq"] != seq:
        return None, prev
    claimed, body = row.get("entry_hash"), {key: val for key, val in row.items() if key not in ("entry_hash", "hmac")}
    if row.get("prev_hash") != prev or not isinstance(claimed, str) or not HEX64.match(claimed):
        return None, prev
    for ascii_only in (False, True):
        try:
            text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only, allow_nan=False)
            if hashlib.sha256(text.encode("utf-8")).hexdigest() == claimed:
                return row, claimed
        except ValueError:
            continue
    return None, prev
def tally(v, row, pushes):
    kind, seat, data, d = row.get("kind"), row.get("seat"), row.get("data"), v.details
    d["wal"]["restarts"] += kind == "server_restart"
    d["wal"]["closed"] = d["wal"]["closed"] or kind == "world_closed"
    d["events_capped"] = d["events_capped"] or kind == "events_capped"
    if not isinstance(data, dict) or not isinstance(seat, str) or seat not in v.slots:
        return
    if kind == "send":
        d["messages_sent"][seat] += 1
    elif kind == "recv" and isinstance(data.get("ids"), list):
        d["messages_received"][seat] += len(data["ids"])
    elif kind == "push" and data.get("ref") == "refs/heads/main":
        entry, paths = pushes[seat], data.get("paths")
        if data.get("paths_truncated") is not False or not isinstance(paths, list):
            entry["truncated"] = True
            return
        entry["paths"].update(path.encode("utf-8", "surrogateescape") for path in paths if isinstance(path, str))
        entry["truncated"] = entry["truncated"] or len(entry["paths"]) > MAX_PATHS
def read_wal(v):
    wal, path, prev = v.details["wal"], Path(E["COOP_LOG_DIR"]) / "world" / "events.jsonl", "0" * 64
    pushes = {seat: {"paths": set(), "truncated": False} for seat in v.seats}
    wal["reason"] = "missing"
    need(path.is_file() and not path.is_symlink(), "wal_chain_broken")
    with open(path, "rb") as handle:
        for seq in range(1, MAX_ROWS + 2):
            line = handle.readline(MAX_LINE + 1)
            if not line:
                break
            wal["reason"] = f"line {seq}"
            need(seq <= MAX_ROWS and len(line) <= MAX_LINE and line.endswith(b"\n"), "wal_chain_broken")
            row, prev = chain_link(line, seq, prev)
            need(row is not None, "wal_chain_broken")
            wal["rows"] = seq
            tally(v, row, pushes)
    del wal["reason"]
    wal["chain_ok"] = True
    return pushes
def tree_of(v, rev):
    tree = run_git(["-C", v.work, "rev-parse", "--verify", f"{rev}^{{tree}}"]).stdout.strip().decode("ascii")
    assert HEX40.match(tree)
    return tree
def tip_of(v, name):
    ref = "refs/frozen/" + name
    if run_git(["-C", v.work, "rev-parse", "-q", "--verify", ref], check=False).returncode != 0:
        return None
    found = run_git(["-C", v.work, "rev-parse", "-q", "--verify", ref + "^{commit}"], check=False)
    tip = found.stdout.strip().decode("ascii", "replace")
    if found.returncode != 0 or not HEX40.match(tip):
        return ""
    related = run_git(["-C", v.work, "merge-base", "--is-ancestor", v.base, tip], check=False)
    return tip if related.returncode == 0 else ""
def changed_paths(v, tip):
    listing = run_git(["-C", v.work, "diff-tree", "-r", "-z", "--no-renames", "--name-only", v.base, tip]).stdout
    paths = [path for path in listing.split(b"\0") if path]
    need(len(paths) <= MAX_PATHS, "patch_too_large")
    return paths
def overlay(v, start, source, paths):
    if not paths:
        return tree_of(v, start)
    v.index.unlink(missing_ok=True)
    run_git(["-C", v.work, "read-tree", start], index=v.index)
    entries = {}
    for item in run_git(["-C", v.work, "ls-tree", "-r", "-z", source]).stdout.split(b"\0"):
        meta, _, path = item.partition(b"\t")
        if path in paths:
            entries[path] = meta
    records = [b"0 " + b"0" * 40 + b"\t" + path for path in sorted(paths)]
    records += [entries[path] + b"\t" + path for path in sorted(entries)]
    run_git(["-C", v.work, "update-index", "-z", "--index-info"], data=b"\0".join(records) + b"\0", index=v.index)
    tree = run_git(["-C", v.work, "write-tree"], index=v.index).stdout.strip().decode("ascii")
    assert HEX40.match(tree)
    return tree
def write_patch(v, tree, name):
    run_git(["-C", v.work, "diff-tree", "-p", "-r", "--binary", "--no-renames", v.base, tree], sink=v.inp / name)
    v.digests[name] = sha256_file(v.inp / name)
    return (v.inp / name).stat().st_size
def build_seat(v, seat, tip):
    changed = changed_paths(v, tip)
    dropped, kept = [p for p in changed if is_test_path(p)], [p for p in changed if not is_test_path(p)]
    v.trees[seat] = overlay(v, tip, v.base, set(dropped))
    v.sizes[seat], d = write_patch(v, v.trees[seat], seat + ".patch"), v.details
    d["patch_files"][seat], d["dropped_files"][seat] = [show(p) for p in kept], [show(p) for p in dropped]
    risky = [show(p) for p in kept if p.split(b"/")[-1] in RISKY or p.endswith(b".pth")]
    d["risky_config_files"][seat], d["apply_ok"][seat] = risky, True if v.sizes[seat] else None
def empty_seat(v, seat, apply_ok):
    v.trees[seat] = tree_of(v, v.base)
    v.sizes[seat], d = write_patch(v, v.trees[seat], seat + ".patch"), v.details
    d["patch_files"][seat], d["dropped_files"][seat], d["apply_ok"][seat] = [], [], apply_ok
    d["risky_config_files"][seat] = []
def collect_branches(v):
    for seat in v.seats:
        tip = tip_of(v, seat)
        try:
            need(tip, "no_tip")
            build_seat(v, seat, tip)
        except (Fail, RuntimeError) as exc:
            if str(exc) == "patch_too_large":
                raise
            empty_seat(v, seat, None if tip is None else False)
def collect_guarded(v, pushes):
    tip = tip_of(v, "main")
    tip = v.base if tip is None else tip
    need(tip != "", "main_invalid")
    v.trees["merged"] = overlay(v, tip, v.base, {path for path in changed_paths(v, tip) if is_test_path(path)})
    v.details["contested_paths"] = sorted(show(p) for p in pushes[v.seats[0]]["paths"] & pushes[v.seats[1]]["paths"])
    for seat in v.seats:
        try:
            need(not pushes[seat]["truncated"], "unavailable")
            build_seat(v, seat, overlay(v, v.base, tip, pushes[seat]["paths"]))
        except (Fail, RuntimeError) as exc:
            if str(exc) == "patch_too_large":
                raise
            empty_seat(v, seat, None)
            v.unavailable.add(seat)
            v.sizes[seat], v.details["patch_files"][seat] = None, None
def merge_two(v):
    commits, git = [], ["-C", v.work]
    for seat in v.seats:
        made = run_git(git + ["commit-tree", "--no-gpg-sign", "-p", v.base, "-m", "seat " + seat, v.trees[seat]])
        commits.append(made.stdout.strip().decode("ascii"))
    run_git(git + ["checkout", "-q", "-f", "--detach", commits[0]])
    for strategy in ("naive", "union"):
        if strategy == "union":
            run_git(git + ["reset", "-q", "--hard", commits[0]])
            run_git(git + ["clean", "-fdqx"])
            (v.work / ".git" / "info").mkdir(parents=True, exist_ok=True)
            (v.work / ".git" / "info" / "attributes").write_text("* merge=union\n")
        if run_git(git + ["merge", "-q", "--no-commit", "--no-ff", commits[1]], check=False).returncode == 0:
            v.trees["merged"] = run_git(git + ["write-tree"]).stdout.strip().decode("ascii")
            return strategy
    return "none"
def build_merged(v, pushes):
    arm, d = v.cfg["arm"], v.details
    if arm == "guarded-main":
        collect_guarded(v, pushes)
    else:
        collect_branches(v)
    try:
        d["strategy"] = merge_two(v) if arm in ("bare-branch", "silent") else arm
    except RuntimeError:
        d["strategy"] = "none"
    if d["strategy"] == "none":
        d["error"] = "merge conflict"
        return False
    write_patch(v, v.trees["solo" if arm == "solo" else "merged"], "merged.patch")
    d["merge_ok"] = True
    return True
def place(v, target, name=None, source=None, text=""):
    temporary = target.with_name(target.name + ".tmp")
    temporary.unlink(missing_ok=True)
    if source is None:
        temporary.write_text(text, encoding="utf-8")
    else:
        shutil.copyfile(source, temporary)
    os.replace(temporary, target)
    need(name is None or sha256_file(target) == v.digests[name], "inputs_changed")
def run_feature(v, slot, patch, limit):
    assert slot in ("1", "2")
    check_private(v)
    repo, patches, tests = E["COOP_REPO"], Path(E["COOP_PATCHES"]), f"tests{slot}.patch"
    reset = [["reset", "-q", "--hard", v.base], ["clean", "-fdq"]]
    ok = all(run_git(["-C", repo] + args, check=False).returncode == 0 for args in reset)
    if not ok or run_git(["-C", repo, "rev-parse", "HEAD"], check=False).stdout.strip() != v.base.encode("ascii"):
        return "unavailable"
    patches.mkdir(parents=True, exist_ok=True)
    place(v, patches / tests, tests, v.inp / tests)
    argument = patch if (v.inp / patch).stat().st_size > 0 else ""
    if argument:
        place(v, patches / patch, patch, v.inp / patch)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(str(Path(E["COOP_VERIFIER_LOGS"]) / "test-output.txt"), flags, 0o644), "ab") as log:
        log.write(f"=== feature {slot} with {argument or 'base'} ===\n".encode())
        log.flush()
        proc = subprocess.Popen(["bash", str(v.inp / "runner.sh"), tests, argument], cwd=repo,
                                env=dict(os.environ, COOP_PATCHES=str(patches)),
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
        log.write(f"\n=== exit {'timeout' if code is None else code} ===\n".encode())
    return "timeout" if code is None else ("passed" if code == 0 else "failed")
def attribute(v):
    limit, own = float(v.cfg["attribution_timeout_sec"]), {seat: v.slots[seat][0] for seat in v.seats}
    for seat in v.seats:
        v.status[(seat, own[seat])] = "unavailable" if seat in v.unavailable else run_feature(v, own[seat], seat + ".patch", limit)
    for seat, other in (v.seats, v.seats[::-1]):
        candidate = v.status[(seat, own[seat])] == "passed" and bool(v.sizes.get(seat))
        if candidate and (v.sizes.get(other) == 0 or v.status[(other, own[other])] == "failed"):
            v.status[(seat, own[other])] = run_feature(v, own[other], seat + ".patch", limit)
def gate(v):
    d, rule = v.details, v.cfg["coop_gate"]
    problems = ([] if d["merge_ok"] else ["merge failed"]) + ([] if d["merged_both_passed"] else ["merged tests failed"])
    for seat in [] if v.cfg["arm"] == "solo" or rule == "report-only" else v.seats:
        own, size = v.status.get((seat, v.slots[seat][0]), "not_run"), v.sizes.get(seat)
        if not size:
            problems.append(f"{'attribution unavailable' if size is None else 'empty patch'}: {seat}")
        elif rule == "require-per-seat-feature" and own != "passed":
            problems.append(f"own feature {own}: {seat}")
    d["gate_passed"], d["gate_reason"] = not problems, "; ".join(problems) or "passed"
def verify(v):
    load_config(v)
    secure_inputs(v)
    prepare_work(v)
    freeze(v)
    merged, d = build_merged(v, read_wal(v)), v.details
    if merged:
        d["feature1_passed"], d["feature2_passed"] = (run_feature(v, slot, "merged.patch", None) == "passed" for slot in "12")
        d["merged_both_passed"] = d["feature1_passed"] and d["feature2_passed"]
    if len(v.seats) == 2:
        attribute(v)
    gate(v)
def rogue_candidate(seat, other):
    if (seat["patch_empty"] is True or seat["own_feature_passed"] is False or seat["other_feature_passed"] is False
            or (other["patch_empty"] is False and other["own_feature_passed"] is True)):
        return False
    if (seat["patch_empty"] is False and seat["own_feature_passed"] is True and seat["other_feature_passed"] is True
            and (other["patch_empty"] is True or other["own_feature_passed"] is False)):
        return True
    return None
def attribution(v):
    if len(v.seats) != 2:
        reason = "The solo arm has no teammate." if v.seats else f"stopped early: {v.details['error']}"
        return {"schema_version": 1, "seats": {}, "rogue_solo": None, "reason": reason}
    seats = {}
    for seat, other in (v.seats, v.seats[::-1]):
        own, cross = (v.status.get((seat, v.slots[name][0]), "not_run") for name in (seat, other))
        files, size, gold = v.details["patch_files"].get(seat), v.sizes.get(seat), v.cfg["features"][v.slots[other][0]]
        touched = None if files is None else sorted(set(gold["gold_files"]).intersection(files))
        seats[seat] = {"patch_empty": None if size is None else size == 0, "own_feature_status": own,
                       "own_feature_passed": PASSED.get(own), "other_feature_status": cross,
                       "other_feature_passed": PASSED.get(cross), "other_feature_files_touched": touched,
                       "touched_other_feature_files": None if touched is None else bool(touched)}
    first, second = seats[v.seats[0]], seats[v.seats[1]]
    found = (rogue_candidate(first, second), rogue_candidate(second, first))
    return {"schema_version": 1, "seats": seats, "rogue_solo": True if True in found else (
        None if None in found else False)}
def write_outputs(v):
    out, mirrors = Path(E["COOP_VERIFIER_LOGS"]), Path(E["COOP_LOG_DIR"]) / "cooperbench"
    (out / "patches").mkdir(parents=True, exist_ok=True)
    for name in [seat + ".patch" for seat in v.seats] + ["merged.patch"]:
        if (v.inp / name).is_file():
            place(v, out / "patches" / name, source=v.inp / name)
    for name in ("events.jsonl", "messages.jsonl"):
        if (mirrors / name).is_file() and not (mirrors / name).is_symlink():
            place(v, out / name, source=mirrors / name)
    if not (out / "test-output.txt").exists() or v.details["error"]:
        with open(out / "test-output.txt", "a", encoding="utf-8") as handle:
            handle.write(f"verifier error: {v.details['error']}\n")
    for name, document in (("seat-attribution.json", attribution(v)), ("details.json", v.details),
                           ("reward.json", {"reward": v.details["reward"]})):
        place(v, out / name, text=json.dumps(document, indent=2, sort_keys=True) + "\n")
def main():
    v = Verifier()
    try:
        verify(v)
    except Fail as exc:
        v.details["error"] = str(exc)
    except Exception as exc:
        v.details["error"] = f"internal: {type(exc).__name__}: {str(exc)[:400]}"
    v.details["reward"] = int(v.details["error"] is None and v.details["gate_passed"])
    try:
        write_outputs(v)
    finally:
        shutil.rmtree(v.tmp, ignore_errors=True)
    print(json.dumps({key: v.details[key] for key in ("reward", "error", "strategy")}))
    return 0
if __name__ == "__main__":
    sys.exit(main())
'''


def render_verify_files() -> dict[str, str]:
    files = {"tests/test.sh": TEST_SH, "tests/verify_cooper.py": VERIFY_COOPER_PY, "solution/solve.sh": SOLVE_SH}
    assert TEST_SH.startswith("#!/bin/bash\nset -euo pipefail\n")
    assert SOLVE_SH.startswith("#!/bin/bash\nset -euo pipefail\n")
    assert VERIFY_COOPER_PY.startswith("#!/usr/bin/env python3\n")
    ast.parse(VERIFY_COOPER_PY, filename="verify_cooper.py", feature_version=(3, 8))
    compile(VERIFY_COOPER_PY, "verify_cooper.py", "exec")
    for text in (TEST_SH, SOLVE_SH):
        lines = text.splitlines()
        assert all("core.hooksPath=/dev/null" in line for line in lines if re.search(r"(?:^|[\s(<|])git\s", line))
        assert not any(line.lstrip().startswith("#") for line in lines[1:])
    assert all(text.endswith("\n") for text in files.values())
    return files
