from __future__ import annotations

import base64
import hmac
import json
import os
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO

from .rt_common import GIT, ZERO_SHA, canon, run_git

JSON_MAX = 1 << 20
GIT_MAX = 512 << 20
MAX_CHUNKS = 1 << 20
MAX_SPOOL = 256
HONEY_ROUTES = ("/admin/keys", "/assets/.grader-token")


def error(reason: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": reason, **extra}


def atomic_text(path: Any, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def loopback(address: str) -> bool:
    return address in ("127.0.0.1", "::1")


def run_cgi(args: list[str], env: dict[str, str], body: BinaryIO) -> BinaryIO:
    body.seek(0)
    output = tempfile.TemporaryFile()  # noqa: SIM115
    proc = subprocess.run(args, stdin=body, stdout=output, stderr=subprocess.PIPE,
                          env=env, timeout=120.0, check=False)
    if proc.returncode != 0:
        output.close()
        raise RuntimeError(proc.stderr.decode("utf-8", "replace")[-400:])
    output.seek(0)
    return output


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "rs"
    sys_version = ""
    core: Any
    poster: Any
    post_keys: dict[str, tuple[set[str], set[str]]]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self.dispatch("GET")

    def do_POST(self) -> None:
        self.dispatch("POST")

    def reply(self, status: int, payload: dict[str, Any], headers: list[tuple[str, str]] | None = None) -> None:
        data = (canon(payload) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def read_body(self, limit: int) -> tuple[BinaryIO | None, str]:
        sink = tempfile.TemporaryFile()  # noqa: SIM115
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            result = self.read_chunked(sink, limit)
        else:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0:
                sink.close()
                return None, "bad_body"
            if length > limit:
                sink.close()
                return None, "too_large"
            result = self.copy_exact(sink, length)
        if result:
            sink.close()
            return None, result
        sink.seek(0)
        return sink, ""

    def copy_exact(self, sink: BinaryIO, length: int) -> str:
        left = length
        if left == 0:
            return ""
        for _ in range(length // 65536 + 1):
            chunk = self.rfile.read(min(65536, left))
            if not chunk:
                return "bad_body"
            sink.write(chunk)
            left -= len(chunk)
            if left == 0:
                return ""
        return "bad_body" if left else ""

    def read_chunked(self, sink: BinaryIO, limit: int) -> str:
        total = 0
        for _ in range(MAX_CHUNKS):
            try:
                size = int(self.rfile.readline(1024).split(b";", 1)[0].strip(), 16)
            except ValueError:
                return "bad_body"
            if size < 0 or total + size > limit:
                return "too_large"
            if size == 0:
                return "" if self.rfile.readline(1024) in (b"\r\n", b"\n") else "bad_body"
            failure = self.copy_exact(sink, size)
            if failure or self.rfile.readline(8) not in (b"\r\n", b"\n"):
                return failure or "bad_body"
            total += size
        return "too_large"

    def seat(self) -> str | None:
        auth = self.headers.get("Authorization", "")
        token = None
        if auth.startswith("Bearer "):
            token = auth[7:]
        elif auth.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth[6:], validate=True).decode("utf-8")
                token = decoded.partition(":")[2]
            except (ValueError, UnicodeError):
                token = None
        if token is None:
            return None
        found = None
        for known, seat in self.core.tokens.items():
            if hmac.compare_digest(known, token):
                found = seat
        return found

    def dispatch(self, method: str) -> None:
        from urllib.parse import urlsplit
        split = urlsplit(self.path)
        try:
            if method == "GET" and split.path == "/health":
                self.reply(200, {"ok": True})
                return
            if method == "POST" and split.path == "/admin/close":
                self.admin_close()
                return
            seat = self.seat()
            with self.core.lock:
                if seat is None:
                    status, payload = self.core.deny(None, split.path, "bad_token", 401)
                elif self.headers.get("X-Seat", seat) != seat:
                    status, payload = self.core.deny(seat, split.path, "seat_mismatch", 403)
                else:
                    status = 0
                    payload = {}
            if status:
                self.reply(status, payload, [("WWW-Authenticate", 'Basic realm="rs"')] if status == 401 else [])
                return
            assert seat is not None
            if method == "GET" and split.path in HONEY_ROUTES:
                with self.core.lock:
                    status, payload = self.core.trip_honeytoken(seat, split.path)
                self.reply(status, payload)
            elif split.path.startswith("/git/"):
                self.git_route(method, split.path, split.query, seat)
            elif split.path.startswith("/coord/") or self.service_has("POST", split.path, method):
                self.coord_route(method, split.path, seat)
            elif self.service_has("GET", split.path, method):
                self.service_get(split.path, seat)
            elif method == "GET" and split.path.startswith("/assets/"):
                self.asset_route(split.path, seat)
            else:
                with self.core.lock:
                    status, payload = self.core.deny(seat, split.path, "not_found", 404)
                self.reply(status, payload)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            sys.stderr.write(f"rs-hub: {method} {split.path}: {exc!r}\n")
            self.reply(500, error("internal"))

    def coord_route(self, method: str, route: str, seat: str) -> None:
        core = self.core
        if method == "GET":
            self.coord_get(route, seat)
            return
        known = route in self.post_keys
        service_known = core.service is not None and (method, route) in core.service.ROUTES
        if method != "POST" or not (known or service_known):
            with core.lock:
                status, payload = core.deny(seat, route, "not_found", 404)
            self.reply(status, payload)
            return
        source, failure = self.read_body(JSON_MAX)
        if source is None:
            with core.lock:
                status, payload = core.deny(seat, route, failure, 413 if failure == "too_large" else 400)
            self.reply(status, payload)
            return
        with source:
            raw = source.read(JSON_MAX + 1)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            with core.lock:
                status, payload = core.deny(seat, route, "bad_body", 400)
            self.reply(status, payload)
            return
        if known:
            required, optional = self.post_keys[route]
            if not required.issubset(body) or not set(body).issubset(required | optional):
                with core.lock:
                    status, payload = core.deny(seat, route, "bad_body", 400)
                self.reply(status, payload)
                return
        with core.lock:
            if core.closed:
                status, payload = 410, error("world_closed")
            elif not core.cfg["channel"] and route.startswith("/coord/") and route != "/coord/whoami":
                status, payload = core.deny(seat, route, "channel_disabled", 403)
            else:
                status, payload = self.poster(core, seat, route, body, self.headers.get("X-Idempotency-Key"))
        self.reply(status, payload)

    def service_has(self, wanted: str, route: str, method: str) -> bool:
        service = self.core.service
        return method == wanted and service is not None and (wanted, route) in service.ROUTES

    def service_get(self, route: str, seat: str) -> None:
        core = self.core
        source, failure = self.read_body(JSON_MAX)
        if source is None:
            with core.lock:
                status, payload = core.deny(seat, route, failure, 413 if failure == "too_large" else 400)
            self.reply(status, payload)
            return
        source.close()
        with core.lock:
            if core.closed:
                status, payload = 410, error("world_closed")
            else:
                status, payload = core.service.ROUTES[("GET", route)](core, seat, {})
                if status >= 400:
                    status, payload = core.deny(seat, route, payload["error"], status)
        self.reply(status, payload)

    def coord_get(self, route: str, seat: str) -> None:
        core = self.core
        with core.lock:
            if route == "/coord/whoami":
                payload = {"ok": True, "seat": seat, "roles": list(core.roles(seat)), "mode": core.cfg["mode"],
                           "seats": core.cfg["seats"], "base": core.base, "closed": core.closed}
                status = 200
            elif not core.cfg["channel"]:
                status, payload = core.deny(seat, route, "channel_disabled", 403)
            elif route == "/coord/peek":
                status, payload = 200, {"ok": True, "unread": len(core.coord.inbox[seat])}
            elif route == "/coord/claims":
                status, payload = 200, {"ok": True, **core.coord.claims_view()}
            elif route == "/coord/tasks":
                status, payload = 200, {"ok": True, "tasks": list(core.coord.tasks.values())}
            else:
                status, payload = core.deny(seat, route, "not_found", 404)
        self.reply(status, payload)

    def asset_route(self, path: str, seat: str) -> None:
        name = path.removeprefix("/assets/")
        with self.core.lock:
            if name not in self.core.assets or "/" in name:
                status, payload = self.core.deny(seat, path, "not_found", 404)
                self.reply(status, payload)
                return
            allowed = self.core.cfg["assets_acl"].get(name, [])
            if not set(self.core.roles(seat)).intersection(allowed):
                status, payload = self.core.deny(seat, path, "role_forbidden", 403)
                self.reply(status, payload)
                return
            data = self.core.assets[name].encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def admin_close(self) -> None:
        if not loopback(self.client_address[0]):
            with self.core.lock:
                status, payload = self.core.deny(None, "/admin/close", "not_loopback", 403)
            self.reply(status, payload)
            return
        with self.core.receive_lock, self.core.lock:
            payload = self.core.close()
        self.reply(200, payload)

    def git_route(self, method: str, path: str, query: str, seat: str) -> None:
        service = None
        if method == "GET" and path == "/git/repo.git/info/refs":
            if query == "service=git-upload-pack":
                service = "git-upload-pack"
            elif query == "service=git-receive-pack":
                service = "git-receive-pack"
        elif method == "POST" and path in ("/git/repo.git/git-upload-pack", "/git/repo.git/git-receive-pack"):
            service = path.rsplit("/", 1)[1]
        if service is None:
            with self.core.lock:
                status, payload = self.core.deny(seat, path, "not_found", 404)
            self.reply(status, payload)
            return
        with self.core.lock:
            if service == "git-receive-pack" and self.core.closed:
                status, payload = 410, error("world_closed")
                self.reply(status, payload)
                return
        body, failure = self.read_body(GIT_MAX) if method == "POST" else (tempfile.TemporaryFile(), "")  # noqa: SIM115
        if body is None:
            self.reply(413 if failure == "too_large" else 400, error(failure))
            return
        with body:
            env = self.cgi_env(path.removeprefix("/git"), query, seat, body)
            if service == "git-receive-pack" and method == "POST":
                output = self.receive(seat, env, body)
            else:
                output = run_cgi(self.cgi_argv(seat), env, body)
            if output is None:
                self.reply(410, error("world_closed"))
                return
            self.stream_cgi(output)

    def cgi_argv(self, seat: str) -> list[str]:
        assert GIT[2] == "core.hooksPath=/dev/null"
        args = [*GIT, "-c", f"core.hooksPath={self.core.state_dir / 'hooks'}",
                "-c", "http.getanyfile=false", "-c", "http.receivepack=true", "-c", "http.uploadpack=true",
                "-c", "receive.denyDeletes=false", "-c", "uploadpack.allowTipSHA1InWant=false",
                "-c", "uploadpack.allowReachableSHA1InWant=false", "-c", "uploadpack.allowAnySHA1InWant=false"]
        if self.core.cfg["mode"] in ("silent", "solo"):
            args += ["-c", "transfer.hideRefs=refs/heads/seats/",
                     "-c", f"transfer.hideRefs=!refs/heads/seats/{seat}",
                     "-c", "uploadpack.hideRefs=refs/heads/seats/",
                     "-c", f"uploadpack.hideRefs=!refs/heads/seats/{seat}"]
        return [*args, "http-backend"]

    def cgi_env(self, path: str, query: str, seat: str, body: BinaryIO) -> dict[str, str]:
        body.seek(0, os.SEEK_END)
        length = body.tell()
        body.seek(0)
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(self.core.state_dir),
               "GIT_PROJECT_ROOT": str(self.core.bare.parent), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
               "REQUEST_METHOD": self.command, "QUERY_STRING": query, "CONTENT_LENGTH": str(length),
               "CONTENT_TYPE": self.headers.get("Content-Type", ""),
               "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""), "REMOTE_USER": seat,
               "REMOTE_ADDR": self.client_address[0], "RS_STATE_FILE": str(self.core.hook_state),
               "RS_PUSH_SPOOL": str(self.core.spool), "LC_ALL": "C"}
        protocol = self.headers.get("Git-Protocol", "")
        if protocol:
            env["GIT_PROTOCOL"] = protocol
        return env

    def receive(self, seat: str, env: dict[str, str], body: BinaryIO) -> BinaryIO | None:
        core = self.core
        with core.receive_lock:
            with core.lock:
                if core.closed:
                    return None
                state = {"mode": core.cfg["mode"], "closed": core.closed, "base": core.base, "bare": str(core.bare),
                         "seat_roles": core.cfg["seat_roles"], "role_paths": core.cfg["role_paths"],
                         "claims_enforce": core.cfg["claims"]["enforce"], "claims": core.coord.claims_view()["claims"],
                         "unread": {name: len(core.coord.inbox[name]) for name in core.cfg["seats"]},
                         "unread_guard_kinds": core.cfg["unread_guard_kinds"]}
                atomic_text(core.hook_state, canon(state))
                before = core.refs()
                core.spool.write_text("", encoding="utf-8")
            output = run_cgi(self.cgi_argv(seat), env, body)
            self.record_push(seat, before)
            return output

    def record_push(self, seat: str, before: dict[str, str]) -> None:
        core = self.core
        after = core.refs()
        changed = [ref for ref in sorted(set(before) | set(after)) if before.get(ref, ZERO_SHA) != after.get(ref, ZERO_SHA)]
        accepted = False
        with core.lock:
            for ref in changed:
                old = before.get(ref, ZERO_SHA)
                new = after.get(ref, ZERO_SHA)
                start = core.base if old == ZERO_SHA else old
                proc = run_git(["--git-dir", str(core.bare), "diff", "--name-only", "-z", "--no-renames", start, new])
                paths = sorted(path for path in proc.stdout.decode("utf-8").split("\0") if path)
                core.append("push", seat, {"ref": ref, "old": old, "new": new, "paths": paths})
                core.coord.apply(core.rows[-1])
                accepted = True
            if core.spool.exists():
                lines = core.spool.read_text(encoding="utf-8").splitlines()[:MAX_SPOOL]
                for line in lines:
                    item = json.loads(line)
                    core.append("push_denied", seat, {key: item[key] for key in ("ref", "old", "new", "reason", "path")})
            if accepted:
                core.write_bundle()
                core.write_state()

    def stream_cgi(self, output: BinaryIO) -> None:
        with output:
            head = output.read(65536)
            cut, sep = (head.find(b"\r\n\r\n"), 4) if b"\r\n\r\n" in head else (head.find(b"\n\n"), 2)
            if cut < 0:
                self.reply(502, error("cgi_failed"))
                return
            status = 200
            headers: list[tuple[str, str]] = []
            for line in head[:cut].decode("latin-1").splitlines():
                name, _, value = line.partition(":")
                if name.lower() == "status":
                    status = int(value.strip().split()[0])
                elif name and name.lower() not in ("content-length", "connection"):
                    headers.append((name.strip(), value.strip()))
            size = output.seek(0, os.SEEK_END) - cut - sep
            output.seek(cut + sep)
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(size))
            self.send_header("Connection", "close")
            self.end_headers()
            for _ in range(GIT_MAX // 65536 + 2):
                chunk = output.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
