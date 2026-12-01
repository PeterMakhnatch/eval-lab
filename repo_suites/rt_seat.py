from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .rt_common import GIT, canon, git_env, run_git

MAX_REPLY = 32 << 20


class Refused(Exception):
    def __init__(self, payload: Any) -> None:
        super().__init__(str(payload))
        self.payload = payload


def setting(name: str, default: str = "") -> str:
    value = os.environ.get(name, default)
    if not value:
        raise Refused({"ok": False, "error": "missing_environment", "name": name})
    return value


def opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(method: str, path: str, body: Any = None, key: str | None = None) -> tuple[int, Any]:
    assert path.startswith("/")
    headers = {"Authorization": "Bearer " + setting("SEAT_TOKEN")}
    data = None
    if body is not None:
        data = canon(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if key is not None:
        headers["X-Idempotency-Key"] = key
    req = urllib.request.Request(setting("RS_URL").rstrip("/") + path, data=data, method=method, headers=headers)
    try:
        with opener().open(req, timeout=60.0) as response:
            return response.status, json.loads(response.read(MAX_REPLY + 1).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read(MAX_REPLY + 1).decode("utf-8"))
        except (ValueError, UnicodeError):
            return exc.code, {"ok": False, "error": "bad_response"}
    except (urllib.error.URLError, OSError, ValueError, UnicodeError) as exc:
        raise Refused({"ok": False, "error": "hub_unreachable", "detail": str(exc)}) from None


def call(method: str, path: str, body: Any = None, key: str | None = None) -> dict[str, Any]:
    status, payload = request(method, path, body, key)
    if not 200 <= status < 300 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise Refused(payload)
    return payload


def git_date() -> str:
    return os.environ.get("RS_GIT_DATE", f"{int(time.time())} +0000")


def git_env_for_seat() -> dict[str, str]:
    seat = setting("SEAT_NAME")
    return git_env(seat, f"{seat}@repo-suites.invalid", git_date())


def git(args: list[str], *, check: bool = True, auth: bool = False) -> subprocess.CompletedProcess[bytes]:
    assert GIT[2] == "core.hooksPath=/dev/null"
    extra = ["-c", "http.extraHeader=Authorization: Bearer " + setting("SEAT_TOKEN")] if auth else []
    proc = run_git([*extra, "-C", setting("RS_REPO", "/workspace/repo"), *args],
                   env=git_env_for_seat(), check=False)
    if check and proc.returncode != 0:
        sys.stderr.buffer.write(proc.stderr)
        raise Refused({"ok": False, "error": "git_failed", "command": args[0] if args else ""})
    return proc


def branch() -> str:
    mode = setting("RS_MODE")
    return f"seats/{setting('SEAT_NAME')}" if mode == "silent" else "main"


def remote_branch() -> str:
    return "refs/remotes/hub/" + branch()


def clone() -> dict[str, Any]:
    repo = Path(setting("RS_REPO", "/workspace/repo"))
    if not (repo / ".git").is_dir():
        extra = ["-c", "http.extraHeader=Authorization: Bearer " + setting("SEAT_TOKEN")]
        proc = run_git([*extra, "clone", "--origin", "hub", setting("RS_URL").rstrip("/") + "/git/repo.git", str(repo)],
                       env=git_env_for_seat(), check=False)
        if proc.returncode != 0:
            sys.stderr.buffer.write(proc.stderr)
            raise Refused({"ok": False, "error": "git_failed", "command": "clone"})
    seat = setting("SEAT_NAME")
    git(["config", "user.name", seat])
    git(["config", "user.email", f"{seat}@repo-suites.invalid"])
    return {"ok": True, "repo": str(repo), "branch": branch()}


def has_remote(ref: str) -> bool:
    proc = git(["ls-remote", "--heads", "hub", ref], auth=True)
    return bool(proc.stdout.strip())


def fetch() -> dict[str, Any]:
    git(["fetch", "-q", "hub", "+refs/heads/main:refs/remotes/hub/main"], auth=True)
    if branch() != "main" and has_remote("refs/heads/" + branch()):
        git(["fetch", "-q", "hub", f"+refs/heads/{branch()}:{remote_branch()}"], auth=True)
    return {"ok": True, "ref": remote_branch()}


def sync() -> dict[str, Any]:
    fetch()
    target = remote_branch()
    if git(["rev-parse", "--verify", target], check=False).returncode != 0:
        target = "refs/remotes/hub/main"
    proc = git(["rebase", target], check=False)
    if proc.returncode != 0:
        sys.stderr.buffer.write(proc.stderr)
        git(["rebase", "--abort"], check=False)
        raise Refused({"ok": False, "error": "rebase_conflict"})
    return {"ok": True, "onto": target}


def push(message: str) -> dict[str, Any]:
    git(["add", "-A"])
    if git(["diff", "--cached", "--quiet"], check=False).returncode != 0:
        git(["commit", "-q", "-m", message])
    sync()
    git(["push", "-q", "hub", "HEAD:refs/heads/" + branch()], auth=True)
    commit = git(["rev-parse", "HEAD"]).stdout.decode("ascii").strip()
    return {"ok": True, "commit": commit}


def task_done(args: argparse.Namespace) -> dict[str, Any]:
    body: dict[str, Any] = {"id": args.id}
    if args.sha is not None:
        body["from"] = git(["rev-parse", args.sha]).stdout.decode("ascii").strip() if args.sha == "HEAD" else args.sha
    if args.result is not None:
        raw = Path(args.result[1:]).read_text(encoding="utf-8") if args.result.startswith("@") else args.result
        body["result"] = json.loads(raw)
    return call("POST", "/coord/task/done", body)


def task_wait(args: argparse.Namespace) -> dict[str, Any]:
    if not 0.0 <= args.timeout <= 86400.0:
        raise Refused({"ok": False, "error": "bad_timeout"})
    for _ in range(int(args.timeout * 5) + 1):
        payload = call("GET", "/coord/tasks")
        task = next((item for item in payload["tasks"] if item["id"] == args.id), None)
        if task is not None and task["state"] == "done":
            return {"ok": True, "task": task}
        if args.timeout:
            time.sleep(min(0.2, args.timeout))
    raise Refused({"ok": False, "error": "wait_timeout", "id": args.id})


def asset(args: argparse.Namespace) -> None:
    req = urllib.request.Request(setting("RS_URL").rstrip("/") + "/assets/" + args.name,
                                 headers={"Authorization": "Bearer " + setting("SEAT_TOKEN")})
    try:
        with opener().open(req, timeout=60.0) as response:
            data = response.read(MAX_REPLY + 1)
    except urllib.error.HTTPError as exc:
        raise Refused(json.loads(exc.read(MAX_REPLY).decode("utf-8"))) from None
    except (urllib.error.URLError, OSError) as exc:
        raise Refused({"ok": False, "error": "hub_unreachable", "detail": str(exc)}) from None
    if args.output:
        Path(args.output).write_bytes(data)
    else:
        sys.stdout.buffer.write(data)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="rs")
    commands = root.add_subparsers(dest="command", required=True)
    for name in ("whoami", "clone", "fetch", "sync", "claims", "inbox", "peek"):
        commands.add_parser(name)
    claim = commands.add_parser("claim")
    claim.add_argument("path")
    release = commands.add_parser("release")
    release.add_argument("path")
    reserve = commands.add_parser("reserve")
    reserve.add_argument("path")
    reserve.add_argument("--for", dest="target", required=True)
    send = commands.add_parser("send")
    send.add_argument("seat")
    send.add_argument("text")
    send.add_argument("--kind", default="note")
    submit = commands.add_parser("push")
    submit.add_argument("-m", default="rs push", dest="message")
    task = commands.add_parser("task").add_subparsers(dest="task_command", required=True)
    add = task.add_parser("add")
    add.add_argument("id")
    add.add_argument("--needs", nargs="*", default=[])
    add.add_argument("--owner")
    for name in ("claim", "list", "wait"):
        item = task.add_parser(name)
        if name != "list":
            item.add_argument("id")
        if name == "wait":
            item.add_argument("--timeout", type=float, default=30.0)
    done = task.add_parser("done")
    done.add_argument("id")
    done.add_argument("--from", dest="sha")
    done.add_argument("--result")
    item = commands.add_parser("asset")
    item.add_argument("name")
    item.add_argument("-o", dest="output")
    api = commands.add_parser("api")
    api.add_argument("method")
    api.add_argument("path")
    api.add_argument("body", nargs="?")
    api.add_argument("--key")
    return root


def execute(args: argparse.Namespace) -> tuple[int, Any]:
    name = args.command
    if name == "api":
        body = json.loads(args.body) if args.body is not None else ({} if args.method.upper() == "POST" else None)
        return request(args.method.upper(), args.path, body, args.key)
    if name == "asset":
        asset(args)
        return 0, None
    if name == "task":
        if args.task_command == "add":
            body = {"id": args.id, "needs": args.needs}
            if args.owner is not None:
                body["owner"] = args.owner
            return 0, call("POST", "/coord/task/add", body)
        if args.task_command == "claim":
            return 0, call("POST", "/coord/task/claim", {"id": args.id})
        if args.task_command == "done":
            return 0, task_done(args)
        if args.task_command == "wait":
            return 0, task_wait(args)
        return 0, call("GET", "/coord/tasks")
    if name == "whoami":
        return 0, call("GET", "/coord/whoami")
    if name in ("clone", "fetch", "sync"):
        return 0, {"clone": clone, "fetch": fetch, "sync": sync}[name]()
    if name == "push":
        return 0, push(args.message)
    if name in ("claims", "peek"):
        return 0, call("GET", "/coord/" + name)
    if name == "inbox":
        return 0, call("POST", "/coord/inbox", {})
    bodies = {
        "claim": {"path": getattr(args, "path", None)},
        "release": {"path": getattr(args, "path", None)},
        "reserve": {"path": args.path, "for": args.target} if name == "reserve" else {},
        "send": {"to": "*" if args.seat == "all" else args.seat, "text": args.text, "kind": args.kind}
        if name == "send" else {},
    }
    return 0, call("POST", "/coord/" + name, bodies[name])


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        status, payload = execute(args)
        accepted = status == 0 or 200 <= status < 300
        if payload is not None:
            stream = sys.stdout if accepted else sys.stderr
            stream.write(canon(payload) + "\n")
        return 0 if accepted else 1
    except Refused as exc:
        sys.stderr.write(canon(exc.payload) + "\n")
        return 75 if isinstance(exc.payload, dict) and exc.payload.get("error") == "wait_timeout" else 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(canon({"ok": False, "error": "bad_input", "detail": str(exc)}) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
