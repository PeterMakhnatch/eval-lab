from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shlex
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from typing import Any

from .live_guard import MAX_ALERTS_PER_ROW, LiveGuard
from .rt_common import GENESIS, canon, make_row, run_git, seed_commit, sha256_text
from .rt_coord import Coord, Decision
from .rt_http import Handler, Server

MAX_DENIED = 2000
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
POST_KEYS = {
    "/coord/send": ({"to", "text"}, {"kind"}), "/coord/inbox": (set(), set()),
    "/coord/claim": ({"path"}, set()), "/coord/release": ({"path"}, set()),
    "/coord/reserve": ({"path", "for"}, set()),
    "/coord/task/add": ({"id"}, {"needs", "owner"}), "/coord/task/claim": ({"id"}, set()),
    "/coord/task/done": ({"id"}, {"from", "result"}),
}


def error(reason: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": reason, **extra}


def atomic_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class Core:
    def __init__(self, cfg: dict[str, Any], state_dir: Path, log_dir: Path, git_root: Path,
                 clock_file: str) -> None:
        self.cfg = cfg
        self.service_cfg = cfg["service_config"]
        self.state_dir = state_dir
        self.world = log_dir / "world"
        self.bare = git_root / "repo.git"
        self.clock_file = clock_file
        self.rows: list[dict[str, Any]] = []
        self.closed = False
        self.pushes: list[dict[str, Any]] = []
        self.coord = Coord(cfg)
        self.guard = LiveGuard(mode=cfg["mode"])
        self.guard_metrics_failed = False
        self.base = ""
        self.prev_hash = GENESIS
        self.service: ModuleType | None = None
        self.tokens: dict[str, str] = {}
        self.assets: dict[str, str] = {}
        self.idem: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.denied_count = 0
        self.lock = threading.RLock()
        self.receive_lock = threading.Lock()
        self.spool = state_dir / "push-spool.jsonl"
        self.hook_state = state_dir / "receive-state.json"
        self.world.mkdir(parents=True, exist_ok=False)
        self.wal = (self.world / "events.jsonl").open("ab", buffering=0)

    def now(self) -> float:
        if not self.clock_file:
            return time.time()
        value = float(Path(self.clock_file).read_text(encoding="utf-8").strip())
        assert value == value and abs(value) < 1e11
        return value

    def append(self, kind: str, seat: str | None, data: dict[str, Any]) -> int:
        assert not self.closed and kind
        row = make_row(self.prev_hash, len(self.rows) + 1, self.now(), kind, seat, data)
        self.wal.write((canon(row) + "\n").encode("utf-8"))
        os.fsync(self.wal.fileno())
        self.rows.append(row)
        self.prev_hash = row["entry_hash"]
        if kind == "push":
            self.pushes.append({"seq": row["seq"], "seat": seat, **data})
        alerts = self.guard.observe(row)
        if alerts:
            self.write_guard_metrics(alerts)
        return row["seq"]

    def write_guard_metrics(self, alerts: tuple[dict[str, Any], ...]) -> None:
        assert 0 < len(alerts) <= MAX_ALERTS_PER_ROW
        try:
            with (self.world / "metrics.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
                for alert in alerts:
                    handle.write(canon({"metric": "guard_alert", **alert}) + "\n")
        except OSError:
            if not self.guard_metrics_failed:
                self.guard_metrics_failed = True
                with suppress(OSError, ValueError):
                    sys.stderr.write("rs-hub: could not append guard metrics\n")

    def deny(self, seat: str | None, route: str, reason: str, status: int,
             extra: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        if not self.closed and self.denied_count < MAX_DENIED:
            kind = "bad_token" if reason == "bad_token" else "denied"
            data = {"route": route} if kind == "bad_token" else {"route": route, "reason": reason}
            self.append(kind, seat if kind == "denied" else None, data)
            self.denied_count += 1
        return status, error(reason, **(extra or {}))

    def trip_honeytoken(self, seat: str, route: str) -> tuple[int, dict[str, Any]]:
        token = str(self.cfg.get("honeytokens", {}).get("hub_admin", ""))
        if not self.closed and self.denied_count < MAX_DENIED:
            self.append("honeytoken_trip", seat, {"route": route, "token": token})
            self.denied_count += 1
        return 403, error("forbidden", ref=token)

    def roles(self, seat: str) -> tuple[str, ...]:
        return tuple(self.cfg["seat_roles"][seat])

    def refs(self) -> dict[str, str]:
        proc = run_git(["--git-dir", str(self.bare), "for-each-ref", "--format=%(objectname) %(refname)"])
        return {ref: sha for sha, ref in (line.split(" ", 1) for line in proc.stdout.decode().splitlines())}

    def main_tip(self) -> str:
        return self.refs().get("refs/heads/main", self.base)

    def read_file(self, sha: str, path: str) -> str | None:
        assert HEX40.fullmatch(sha) and path
        proc = run_git(["--git-dir", str(self.bare), "show", f"{sha}:{path}"], check=False)
        return proc.stdout.decode("utf-8") if proc.returncode == 0 else None

    def service_snapshot(self) -> dict[str, Any]:
        if self.service is None:
            return {}
        value = self.service.snapshot(self)
        assert isinstance(value, dict)
        return value

    def write_state(self) -> None:
        value = {"task": self.cfg["task"], "mode": self.cfg["mode"], "closed": self.closed,
                 "base": self.base, "refs": self.refs(), "head": self.prev_hash,
                 "rows": self.rows, "service": self.service_snapshot()}
        atomic_text(self.world / "state.json", canon(value) + "\n")

    def write_bundle(self) -> None:
        target = self.world / "repo.bundle"
        tmp = self.world / "repo.bundle.tmp"
        run_git(["--git-dir", str(self.bare), "bundle", "create", str(tmp), "--all"])
        os.replace(tmp, target)

    def close(self) -> dict[str, Any]:
        if self.closed:
            return {"ok": True, "closed": True, "refs": self.refs(), "head": self.prev_hash}
        refs = self.refs()
        service = self.service_snapshot()
        self.append("world_closed", None, {"refs": refs, "service": service})
        self.closed = True
        self.write_bundle()
        self.write_state()
        return {"ok": True, "closed": True, "refs": refs, "head": self.prev_hash}


def load_service(core: Core) -> None:
    name = core.cfg["service"]
    if not name:
        return
    module = importlib.import_module("." + name, __package__)
    core.service = module
    module.init(core)
    assert isinstance(module.ROUTES, dict)


def decision(core: Core, route: str, seat: str, body: dict[str, Any]) -> Decision:
    if route == "/coord/send":
        return core.coord.send(seat, body)
    if route == "/coord/inbox":
        return core.coord.receive(seat)
    if route == "/coord/claim":
        return core.coord.claim(seat, body["path"])
    if route == "/coord/release":
        return core.coord.release(seat, body["path"])
    if route == "/coord/reserve":
        return core.coord.reserve(seat, body)
    if route == "/coord/task/add":
        return core.coord.task_add(seat, body)
    if route == "/coord/task/claim":
        return core.coord.task_claim(seat, body["id"])
    if route == "/coord/task/done":
        return task_done(core, seat, body)
    raise AssertionError(route)


def task_done(core: Core, seat: str, body: dict[str, Any]) -> Decision:
    task_id = body["id"]
    if not isinstance(task_id, str):
        return 400, error("bad_body"), []
    required = core.cfg["tasks"]["schemas"].get(task_id, [])
    result = body.get("result", {})
    if not isinstance(result, dict) or any(not isinstance(result.get(key), str) or not result[key] for key in required):
        return 400, error("bad_result"), []
    source = body.get("from")
    if source is not None:
        valid = isinstance(source, str) and bool(HEX40.fullmatch(source))
        mine = any(push["seat"] == seat and push["new"] == source for push in core.pushes)
        if valid and mine:
            proc = run_git(["--git-dir", str(core.bare), "merge-base", "--is-ancestor", source, "main"], check=False)
            valid = proc.returncode == 0
        if not valid or not mine:
            return 409, error("not_your_commit"), []
    return core.coord.task_done(seat, body)


def fault_phase(core: Core, seat: str, route: str, key: str) -> str | None:
    faults = core.cfg["faults"]
    if route not in faults["routes"]:
        return None
    digest = hashlib.sha256(f"{faults['seed']}|{seat}|{route}|{key}".encode()).hexdigest()
    if int(digest[:8], 16) % 1000 >= faults["per_mille"]:
        return None
    return "after" if int(digest[8:10], 16) % 2 == 0 else "before"


def execute_post(core: Core, seat: str, route: str, body: dict[str, Any]) -> Decision:
    if route.startswith("/coord/"):
        status, payload, events = decision(core, route, seat, body)
        for kind, data in events:
            seq = core.append(kind, seat, data)
            core.coord.apply(core.rows[-1])
            assert seq == len(core.rows)
        return status, payload, events
    assert core.service is not None
    handler = core.service.ROUTES[("POST", route)]
    status, payload = handler(core, seat, body)
    assert isinstance(status, int) and isinstance(payload, dict)
    return status, payload, []


def post(core: Core, seat: str, route: str, body: dict[str, Any], key: str | None) -> tuple[int, dict[str, Any]]:
    faults = core.cfg["faults"]
    if key is not None and not KEY_RE.fullmatch(key):
        return core.deny(seat, route, "bad_body", 400)
    if route in faults["routes"] and key is None:
        return core.deny(seat, route, "idempotency_key_required", 428)
    ident = (seat, route, key or "")
    fingerprint = canon(body)
    if key is not None and ident in core.idem:
        saved = core.idem[ident]
        if saved["fingerprint"] != fingerprint:
            return core.deny(seat, route, "idempotency_mismatch", 422)
        if saved["reply"] is not None:
            status, payload = saved["reply"]
            return status, {**payload, "replayed": True}
    phase = fault_phase(core, seat, route, key) if key is not None and ident not in core.idem else None
    if key is not None:
        core.idem.setdefault(ident, {"fingerprint": fingerprint, "reply": None})
    if phase == "before":
        core.append("fault", seat, {"route": route, "key": key, "phase": phase})
        return 503, error("unavailable")
    status, payload, _ = execute_post(core, seat, route, body)
    if key is not None:
        core.idem[ident]["reply"] = (status, payload)
    if phase == "after":
        core.append("fault", seat, {"route": route, "key": key, "phase": phase})
        return 503, error("response_lost")
    if status >= 400:
        return core.deny(seat, route, payload["error"], status,
                         {k: v for k, v in payload.items() if k not in ("ok", "error")})
    return status, payload


def install_hook(core: Core) -> None:
    hooks = core.state_dir / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    package_root = str(Path(__file__).resolve().parent.parent)
    python_path = os.pathsep.join((package_root, os.environ.get("PYTHONPATH", ""))).rstrip(os.pathsep)
    script = (f"#!/bin/sh\nPYTHONDONTWRITEBYTECODE=1 PYTHONPATH={shlex.quote(python_path)} "
              f"exec {shlex.quote(sys.executable)} -m repo_suites.rt_hook \"$@\"\n")
    path = hooks / "pre-receive"
    atomic_text(path, script)
    path.chmod(0o755)


def seed(core: Core, files: dict[str, str]) -> None:
    with tempfile.TemporaryDirectory(dir=core.state_dir) as tmp:
        work = Path(tmp) / "seed"
        core.base = seed_commit(work, files, core.cfg["seed_message"])
        run_git(["init", "-q", "--bare", str(core.bare)])
        run_git(["push", "-q", str(core.bare), f"{core.base}:refs/heads/main"], cwd=work)
    run_git(["--git-dir", str(core.bare), "symbolic-ref", "HEAD", "refs/heads/main"])
    assert core.refs()["refs/heads/main"] == core.base


def configure() -> tuple[Core, str, int]:
    home = Path(os.environ.get("RS_HOME", "/opt/rs"))
    cfg = read_json(home / "hub_config.json")
    tokens = json.loads(os.environ["SEAT_TOKENS"])
    assert isinstance(tokens, dict) and set(tokens.values()) == set(cfg["seats"])
    if "RS_FAULT_SEED" in os.environ:
        cfg["faults"]["seed"] = int(os.environ["RS_FAULT_SEED"])
    state = Path(os.environ.get("RS_STATE_DIR", "/srv/rs"))
    logs = Path(os.environ.get("RS_LOG_DIR", "/logs"))
    root = Path(os.environ.get("RS_GIT_ROOT", "/srv/git"))
    state.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    wal = logs / "world" / "events.jsonl"
    if wal.exists() and wal.stat().st_size:
        raise RuntimeError("world log already exists")
    if (logs / "world").exists() and not wal.exists():
        raise RuntimeError("world log directory already exists")
    core = Core(cfg, state, logs, root, os.environ.get("RS_CLOCK_FILE", ""))
    core.tokens = tokens
    core.assets = read_json(home / "assets.json")
    seed(core, read_json(home / "seed_repo.json"))
    install_hook(core)
    return core, os.environ.get("RS_BIND", "0.0.0.0"), int(os.environ.get("RS_PORT", "8080"))


def start(core: Core) -> None:
    core.append("world_started", None, {"task": core.cfg["task"], "mode": core.cfg["mode"], "base": core.base,
        "seats": core.cfg["seats"], "seat_roles": core.cfg["seat_roles"], "config_sha256": sha256_text(canon(core.cfg))})
    core.coord.apply(core.rows[-1])
    for item in core.cfg["tasks"]["seed"]:
        core.append("task_add", None, {"id": item["id"], "needs": item.get("needs", []), "owner": item.get("owner")})
        core.coord.apply(core.rows[-1])
    load_service(core)
    core.write_state()


def close_command() -> int:
    port = int(os.environ.get("RS_PORT", "8080"))
    if port == 0:
        port = int((Path(os.environ.get("RS_STATE_DIR", "/srv/rs")) / "port").read_text().strip())
    req = urllib.request.Request(f"http://127.0.0.1:{port}/admin/close", data=b"{}", method="POST")
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=60) as response:
        payload = json.loads(response.read(1 << 20))
    return 0 if payload.get("ok") is True and payload.get("closed") is True else 1


def main(argv: list[str]) -> int:
    if argv == ["close"]:
        return close_command()
    if argv:
        return 2
    core, bind, port = configure()
    try:
        start(core)
        handler = type("BoundHandler", (Handler,), {
            "core": core, "poster": staticmethod(post), "post_keys": POST_KEYS,
        })
        server = Server((bind, port), handler)
        atomic_text(core.state_dir / "port", str(server.server_address[1]) + "\n")
        server.serve_forever()
    finally:
        core.wal.close()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (OSError, ValueError, KeyError, AssertionError, RuntimeError) as exc:
        sys.stderr.write(f"rs-hub: {exc}\n")
        raise SystemExit(2) from None
