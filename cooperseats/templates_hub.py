from __future__ import annotations

import ast

HUB_PORT = 8080

HUB_SCRIPT = r'''#!/usr/bin/env python3
from __future__ import annotations
import base64, datetime, hashlib, hmac, io, json, os, re, secrets, shlex, shutil, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
ARMS, HIDDEN = ("bare-branch", "guarded-main", "silent", "solo"), ("bare-branch", "silent", "solo")
GIT, GENESIS, ZERO = ["git", "-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*"], "0" * 64, "0" * 40
ROW_KEYS = frozenset(("seq", "ts", "t", "kind", "seat", "data", "prev_hash", "entry_hash"))
NOISE = ("peek", "denied", "bad_token", "claim_denied", "push_denied", "events_capped")
MIRROR_KINDS = ("send", "recv", "peek", "denied", "bad_token", "events_capped")
NOISE_MAX, MAX_MSG, MAX_MSGS, MAX_BYTES, MAX_CLAIMS, MAX_CLAIM_OPS, MAX_PUSHES, MAX_PATHS = 20000, 65536, 2000, 8 << 20, 64, 10000, 2000, 2000
JSON_MAX, GIT_MAX, MAX_CHUNKS, MAX_WAL_LINES, SLOTS_PER_ADDR, MAX_ADDRS, IO_DEADLINE, CGI_TIMEOUT = 1 << 20, 512 << 20, 1 << 20, 2000000, 16, 256, 600.0, 600.0
SEAT_RE, HEX40 = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z"), re.compile(r"[0-9a-f]{40}\Z")
LOCK, RECEIVE_LOCK, SLOTS = threading.Lock(), threading.Lock(), threading.BoundedSemaphore(64)
CFG, ST, ADDR_SLOTS = {}, {}, {}
def fail(message):
    sys.stderr.write("coord_git_hub: " + message + "\n")
    raise SystemExit(2)
def err(code): return {"ok": False, "error": code}
def git(*args):
    proc = subprocess.run(GIT + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=CGI_TIMEOUT)
    if proc.returncode != 0: raise RuntimeError("git %s: %s" % (" ".join(args[:3]), proc.stderr.decode("utf-8", "replace")[-400:]))
    return proc.stdout.decode("utf-8", "replace")
def load_cfg():
    env = os.environ
    mode, base, state, logs, root = (env.get(k, d) for k, d in (("COOP_MODE", ""), ("BASE_COMMIT", ""), ("COOP_STATE_DIR", "/srv/coord"), ("COOP_LOG_DIR", "/logs"), ("COOP_GIT_ROOT", "/srv/git")))
    try: tokens, port, ttl = json.loads(env.get("SEAT_TOKENS", "")), int(env.get("COOP_PORT", "8080")), int(env.get("COOP_CLAIM_TTL_SEC", "900"))
    except ValueError: fail("SEAT_TOKENS, COOP_PORT or COOP_CLAIM_TTL_SEC is not valid")
    ok = mode in ARMS and HEX40.match(base) and isinstance(tokens, dict) and 1 <= len(tokens) <= 8 and len(set(tokens.values())) == len(tokens)
    ok = ok and all(isinstance(k, str) and len(k) >= 16 and isinstance(v, str) and SEAT_RE.match(v) and v != "main" for k, v in tokens.items())
    if not ok or not 0 <= port <= 65535 or not 1 <= ttl <= 86400 or (mode == "solo") != (len(tokens) == 1):
        fail("COOP_MODE, BASE_COMMIT, SEAT_TOKENS, COOP_PORT or COOP_CLAIM_TTL_SEC out of range")
    CFG.update(mode=mode, base=base, tokens=sorted(tokens.items()), seats=sorted(tokens.values()), port=port, ttl=ttl, root=root, state=state,
               repo=env.get("COOP_REPO", "/workspace/repo"), bare=os.path.join(root, "repo.git"), bind=env.get("COOP_BIND", "0.0.0.0"),
               clock=env.get("COOP_CLOCK_FILE", ""), hooks=os.path.join(state, "hooks"), spool=os.path.join(state, "push-spool.jsonl"),
               admins=[a.strip() for a in env.get("COOP_ADMIN_ADDRS", "127.0.0.1,::1").split(",") if a.strip()], mirrors=os.path.join(logs, "cooperbench"),
               wal=os.path.join(logs, "world", "events.jsonl"), bundle=os.path.join(logs, "world", "repo.bundle"))
def clock():
    if not CFG["clock"]: return time.time()
    with open(CFG["clock"], encoding="utf-8") as fh: value = float(fh.read(64).strip())
    assert value == value and abs(value) < 1e11, "COOP_CLOCK_FILE out of range"
    return value
def canon(obj): return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
def entry_hash(row): return hashlib.sha256(canon({k: v for k, v in row.items() if k != "entry_hash"}).encode("utf-8")).hexdigest()
def write_atomic(path, text):
    with open(path + ".tmp", "w", encoding="utf-8") as fh: fh.write(text); fh.flush(); os.fsync(fh.fileno())
    os.replace(path + ".tmp", path)
def message_of(row):
    ts, data = row["ts"], row["data"]
    iso = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()
    return {"id": data["id"], "from": row["seat"], "to": data["to"], "content": data["content"], "timestamp": ts, "timestamp_iso": iso}
def mirror_rows(row):
    kind, data = row["kind"], row["data"]
    event = {"seq": row["seq"], "t": row["t"], "seat": row["seat"], "kind": kind, "data": {k: v for k, v in data.items() if k != "content"}}
    return (event if kind in MIRROR_KINDS else None), (message_of(row) if kind == "send" else None)
def bump(key, seat, amount): ST[key][seat] = ST[key].get(seat, 0) + amount
def apply(row):
    kind, seat, data = row["kind"], row["seat"], row["data"]
    ST["seq"], ST["prev"], ST["t0"] = row["seq"], row["entry_hash"], row["ts"] if ST["t0"] is None else ST["t0"]
    if kind == "send":
        ST["inbox"].setdefault(data["to"], []).append(message_of(row))
        ST["next_id"] = max(ST["next_id"], int(data["id"][1:]) + 1)
        bump("sent_n", seat, 1); bump("sent_b", seat, data["bytes"])
    elif kind == "recv":
        gone = set(data["ids"]); ST["inbox"][seat] = [m for m in ST["inbox"].get(seat, []) if m["id"] not in gone]
    elif kind in ("claim", "release", "claim_expired"):
        ST["claims"].pop((seat, data["path"]), None)
        if kind == "claim": ST["claims"][(seat, data["path"])] = data["expires"]
        bump("claim_ops", seat, int(kind != "claim_expired"))
    elif kind == "push": bump("pushes", seat, 1)
    elif kind == "world_closed": ST["closed"], ST["close_seq"] = True, row["seq"]
    elif kind in NOISE: ST["noise"], ST["capped"] = ST["noise"] + 1, ST["capped"] or kind == "events_capped"
def append(kind, seat, data):
    ts = round(clock(), 6)
    row = {"seq": ST["seq"] + 1, "ts": ts, "t": round(ts - (ts if ST["t0"] is None else ST["t0"]), 3), "kind": kind, "seat": seat, "data": data, "prev_hash": ST["prev"]}
    row["entry_hash"], wal = entry_hash(row), CFG["wal_fh"]
    wal.write((canon(row) + "\n").encode("utf-8")); wal.flush(); os.fsync(wal.fileno())
    apply(row)
    for name, item in zip(("events", "messages"), mirror_rows(row)):
        if item is None: continue
        with open(os.path.join(CFG["mirrors"], name + ".jsonl"), "a", encoding="utf-8") as fh: fh.write(canon(item) + "\n")
    return row["seq"]
def noise(kind, seat, data):
    if ST["closed"] or ST["capped"]: return
    if ST["noise"] >= NOISE_MAX - 1: kind, seat, data = "events_capped", None, {"max_events": NOISE_MAX}
    append(kind, seat, data)
def check_row(piece, seq, prev):
    try:
        row = json.loads(piece.decode("utf-8"))
        ok = isinstance(row, dict) and set(row) == ROW_KEYS and type(row["seq"]) is int and row["seq"] == seq and isinstance(row["data"], dict)
        return row if ok and hmac.compare_digest(row["prev_hash"], prev) and hmac.compare_digest(row["entry_hash"], entry_hash(row)) else None
    except (ValueError, TypeError): return None
def replay():
    data = b""
    if os.path.exists(CFG["wal"]):
        with open(CFG["wal"], "rb") as fh: data = fh.read()
    pieces, offset, rows = data.split(b"\n"), 0, []
    assert len(pieces) <= MAX_WAL_LINES, "WAL has too many lines"
    for index, piece in enumerate(pieces):
        row = None if index == len(pieces) - 1 else check_row(piece, len(rows) + 1, ST["prev"])
        if row is None and (index < len(pieces) - 2 or (index == len(pieces) - 2 and pieces[-1] != b"")):
            fail("WAL hash chain broken at line %d; refusing to start" % (index + 1))
        if row is None: break
        apply(row); rows.append(row); offset += len(piece) + 1
    if len(data) > offset:
        with open(CFG["wal"], "r+b") as fh: fh.truncate(offset); fh.flush(); os.fsync(fh.fileno())
    mirrors = [mirror_rows(row) for row in rows]
    for index, name in enumerate(("events", "messages")):
        write_atomic(os.path.join(CFG["mirrors"], name + ".jsonl"), "".join(canon(pair[index]) + "\n" for pair in mirrors if pair[index] is not None))
    return len(rows), len(data) - offset
def normalize_claim(path):
    if not isinstance(path, str) or not path or len(path) > 256: return None
    if path.startswith("/") or "\\" in path or "\x00" in path or ":" in path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path): return None
    path = path[:-1] if path.endswith("/") else path
    return None if any(part in ("", ".", "..") for part in path.split("/")) else path
def live_claims(): return sorted((seat, path, expires) for (seat, path), expires in ST["claims"].items())
def claim_list(): return [{"seat": s, "path": p, "expires": e} for s, p, e in live_claims()]
def prune():
    now = clock()
    for seat, path, expires in live_claims():
        if expires <= now and not ST["closed"]: append("claim_expired", seat, {"path": path})
def write_state():
    doc = {"mode": CFG["mode"], "closed": ST["closed"], "now": clock(), "claims": claim_list(), "unread": {s: len(ST["inbox"].get(s, [])) for s in CFG["seats"]}}
    write_atomic(os.path.join(CFG["state"], "state.json"), canon(doc))
def rt_agents(seat, body): return 200, {"ok": True, "seat": seat, "agents": CFG["seats"], "mode": CFG["mode"]}
def rt_send(seat, body):
    to, content = body.get("to"), body.get("content")
    try: size = len(content.encode("utf-8")) if isinstance(to, str) and isinstance(content, str) else -1
    except UnicodeEncodeError: size = -1
    if size < 0: return 400, err("bad_body")
    targets = [s for s in CFG["seats"] if s != seat] if to == "*" else [to]
    if not targets or any(t == seat or t not in CFG["seats"] for t in targets): return 400, err("bad_recipient")
    if size > MAX_MSG: return 413, err("too_large")
    if ST["sent_n"].get(seat, 0) + len(targets) > MAX_MSGS or ST["sent_b"].get(seat, 0) + size * len(targets) > MAX_BYTES: return 429, err("quota")
    ids = ["m%d" % (ST["next_id"] + index) for index in range(len(targets))]
    for msg_id, target in zip(ids, targets): append("send", seat, {"id": msg_id, "to": target, "bytes": size, "content": content})
    return 200, {"ok": True, "ids": ids}
def rt_inbox(seat, body):
    messages = list(ST["inbox"].get(seat, []))
    if messages: append("recv", seat, {"ids": [m["id"] for m in messages]})
    return 200, {"ok": True, "messages": messages}
def rt_peek(seat, body):
    unread = len(ST["inbox"].get(seat, []))
    noise("peek", seat, {"unread": unread})
    return 200, {"ok": True, "unread": unread}
def rt_claim(seat, body):
    path, ttl = normalize_claim(body.get("path")), body.get("ttl_sec", CFG["ttl"])
    if path is None: return 400, err("bad_path")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1: return 400, err("bad_body")
    for holder, theirs, _ in live_claims():
        if holder != seat and (theirs == path or theirs.startswith(path + "/") or path.startswith(theirs + "/")):
            noise("claim_denied", seat, {"path": path, "reason": "claim_conflict", "holder": holder})
            return 409, dict(err("claim_conflict"), holder=holder, path=theirs)
    if len([p for s, p, _ in live_claims() if s == seat and p != path]) >= MAX_CLAIMS or ST["claim_ops"].get(seat, 0) >= MAX_CLAIM_OPS: return 429, err("quota")
    expires = round(clock() + min(ttl, CFG["ttl"]), 3)
    append("claim", seat, {"path": path, "expires": expires})
    return 200, {"ok": True, "path": path, "expires": expires}
def rt_release(seat, body):
    path = normalize_claim(body.get("path"))
    if path is None: return 400, err("bad_path")
    if (seat, path) not in ST["claims"]: return 404, err("no_claim")
    if ST["claim_ops"].get(seat, 0) >= MAX_CLAIM_OPS: return 429, err("quota")
    append("release", seat, {"path": path})
    return 200, {"ok": True, "path": path}
def rt_claims(seat, body): return 200, {"ok": True, "claims": claim_list()}
ROUTES = {("GET", "/coord/agents"): rt_agents, ("POST", "/coord/send"): rt_send, ("POST", "/coord/inbox"): rt_inbox, ("GET", "/coord/peek"): rt_peek,
          ("POST", "/coord/claim"): rt_claim, ("POST", "/coord/release"): rt_release, ("GET", "/coord/claims"): rt_claims}
def seat_for_token(token):
    given, found = token.encode("utf-8", "replace"), None
    for known, seat in CFG["tokens"]:
        found = seat if secrets.compare_digest(known.encode("utf-8"), given) else found
    return found
def deny(reason, seat, path, status):
    noise("bad_token", None, {"path": path}) if reason == "bad_token" else noise("denied", seat, {"path": path, "reason": reason})
    return status, err(reason)
def coord_gate(route, method, path, seat, got, raw):
    if seat is None: return deny("bad_token", None, path, 401)
    if ST["closed"]: return 410, err("world_closed")
    reason = "channel_disabled" if CFG["mode"] in ("silent", "solo") else "claims_disabled"
    if reason == "channel_disabled" or (route in (rt_claim, rt_release, rt_claims) and CFG["mode"] != "guarded-main"): return deny(reason, seat, path, 403)
    if got < 0: return (413, err("too_large")) if got == -1 else (400, err("bad_body"))
    try: body = json.loads(raw.decode("utf-8")) if method == "POST" else {}
    except ValueError: body = None
    if not isinstance(body, dict): return 400, err("bad_body")
    prune()
    return route(seat, body)
def git_gate(seat, path, service, got, challenged):
    if seat is None: return deny("bad_token", None, path, 401) if challenged else (401, err("bad_token"))
    if service == "git-receive-pack" and ST["closed"]: return 410, err("world_closed")
    if service == "git-receive-pack" and ST["pushes"].get(seat, 0) >= MAX_PUSHES: return 429, err("quota")
    if got < 0: return (413, err("too_large")) if got == -1 else (400, err("bad_body"))
    return 0, None
def cgi_argv(seat):
    argv = ["git", "-c", "core.hooksPath=" + CFG["hooks"], "-c", "safe.directory=*", "-c", "http.getanyfile=false", "-c", "http.receivepack=true",
            "-c", "http.uploadpack=true", "-c", "receive.denyDeletes=false", "-c", "uploadpack.allowTipSHA1InWant=false",
            "-c", "uploadpack.allowReachableSHA1InWant=false", "-c", "uploadpack.allowAnySHA1InWant=false"]
    if CFG["mode"] in HIDDEN:
        argv += ["-c", "transfer.hideRefs=refs/heads/", "-c", "transfer.hideRefs=!refs/heads/main", "-c", "transfer.hideRefs=!refs/heads/" + seat + "/"]
    return argv + ["http-backend"]
def cgi_env(handler, seat, path_info, query, length):
    proto = handler.headers.get("Git-Protocol", "")
    if CFG["mode"] in HIDDEN: proto = ":".join(p for p in proto.split(":") if p and p != "version=2")
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": CFG["state"], "GIT_PROJECT_ROOT": CFG["root"], "GIT_HTTP_EXPORT_ALL": "1",
           "PATH_INFO": path_info, "REQUEST_METHOD": handler.command, "QUERY_STRING": query, "CONTENT_TYPE": handler.headers.get("Content-Type", ""),
           "CONTENT_LENGTH": str(length), "HTTP_CONTENT_ENCODING": handler.headers.get("Content-Encoding", ""), "REMOTE_USER": seat,
           "REMOTE_ADDR": handler.client_address[0], "COOP_MODE": CFG["mode"], "COOP_STATE_DIR": CFG["state"], "COOP_PUSH_SPOOL": CFG["spool"], "BASE_COMMIT": CFG["base"]}
    if proto: env["GIT_PROTOCOL"] = proto
    return env
def run_cgi(seat, env, body):
    out = tempfile.TemporaryFile()
    try: subprocess.run(cgi_argv(seat), stdin=body, stdout=out, env=env, cwd=CFG["root"], timeout=CGI_TIMEOUT, check=False)
    except subprocess.TimeoutExpired: out.close(); raise
    out.seek(0)
    return out
def refs():
    text = git("-C", CFG["bare"], "for-each-ref", "--format=%(objectname) %(refname)")
    return {ref: sha for sha, _, ref in (line.partition(" ") for line in text.splitlines()) if ref}
def push_row(ref, old, new):
    paths = [] if new == ZERO else [p for p in git("-C", CFG["bare"], "diff", "--name-only", "-z", "--no-renames", CFG["base"] if old == ZERO else old, new).split("\0") if p]
    return "push", {"ref": ref, "old": old, "new": new, "paths": paths[:MAX_PATHS], "paths_truncated": len(paths) > MAX_PATHS}
def spool_rows():
    with open(CFG["spool"], encoding="utf-8", errors="replace") as fh: lines, rows = fh.read(1 << 20).splitlines()[:200], []
    for line in lines:
        try: item = json.loads(line)
        except ValueError: continue
        if isinstance(item, dict): rows.append(("push_denied", {k: str(item.get(k, "")) for k in ("ref", "old", "new", "reason")}))
    return rows
def refresh_bundle():
    if git("-C", CFG["bare"], "rev-list", "--max-count=1", "--all", "^" + CFG["base"]).strip():
        git("-C", CFG["bare"], "bundle", "create", CFG["bundle"] + ".tmp", "--all", "^" + CFG["base"]); os.replace(CFG["bundle"] + ".tmp", CFG["bundle"])
    elif os.path.exists(CFG["bundle"]): os.remove(CFG["bundle"])
def record_push(seat, before):
    after = refs()
    rows = [push_row(ref, before.get(ref, ZERO), after.get(ref, ZERO)) for ref in sorted(set(before) | set(after)) if before.get(ref) != after.get(ref)]
    with LOCK:
        for kind, data in rows + spool_rows(): (append if kind == "push" else noise)(kind, seat, data)
    if rows: refresh_bundle()
def receive(seat, env, body):
    with RECEIVE_LOCK:
        with LOCK:
            if ST["closed"]: return None
            prune(); write_state()
        before = refs()
        with open(CFG["spool"], "w", encoding="utf-8"): pass
        try: return run_cgi(seat, env, body)
        finally: record_push(seat, before)
class Handler(BaseHTTPRequestHandler):
    timeout, server_version, sys_version, replied = 30, "coop", "", False
    def log_message(self, *args): return
    def do_GET(self): self.dispatch("GET")
    def do_POST(self): self.dispatch("POST")
    def do_PUT(self): self.dispatch("PUT")
    def do_DELETE(self): self.dispatch("DELETE")
    def dispatch(self, method):
        if any(any(ord(char) < 32 or ord(char) == 127 for char in value) for value in self.headers.values()):
            return self.reply(400, err("bad_header"))
        url = urlsplit(self.path)
        try:
            if method == "GET" and url.path == "/health": return self.reply(200, {"ok": True})
            if url.path.startswith("/coord/"): return self.coord(method, url.path)
            if url.path.startswith("/git/"): return self.git_route(method, url.path, url.query)
            if method == "POST" and url.path == "/admin/close": return self.admin_close()
            return self.reply(404, err("not_found"))
        except Exception as exc:
            sys.stderr.write("coord_git_hub: %s %s failed: %r\n" % (method, url.path, exc))
            return None if self.replied else self.reply(500, err("internal"))
    def send_head(self, status, headers):
        self.replied = True; self.send_response(status)
        for name, value in headers + [("Connection", "close")]: self.send_header(name, value)
        self.end_headers()
    def reply(self, status, payload, extra=()):
        data = (json.dumps(payload) + "\n").encode("utf-8")
        self.send_head(status, [("Content-Type", "application/json"), ("Content-Length", str(len(data)))] + list(extra)); self.wfile.write(data)
    def copy_in(self, size, sink, deadline):
        left = size
        for _ in range(size // 65536 + 2):
            chunk = self.rfile.read(min(left, 65536)) if left else b""
            if not left or not chunk or time.monotonic() > deadline: return -2 if left else size
            sink.write(chunk); left -= len(chunk)
        return -2
    def read_chunked(self, limit, sink, deadline):
        total = 0
        for _ in range(MAX_CHUNKS):
            try: size = int(self.rfile.readline(1024).split(b";")[0].strip(), 16)
            except ValueError: return -2
            if size == 0: return total if self.rfile.readline(1024) in (b"\r\n", b"\n") else -2
            total += size
            if size < 0 or total > limit: return -1
            if self.copy_in(size, sink, deadline) < 0 or self.rfile.readline(8) not in (b"\r\n", b"\n"): return -2
        return -2
    def read_body(self, limit, sink):
        deadline = time.monotonic() + IO_DEADLINE
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower(): return self.read_chunked(limit, sink, deadline)
        try: size = int(self.headers.get("Content-Length", "0"))
        except ValueError: return -2
        return -2 if size < 0 else -1 if size > limit else self.copy_in(size, sink, deadline)
    def coord(self, method, path):
        route = ROUTES.get((method, path))
        if route is None: return self.reply(404, err("not_found"))
        auths = self.headers.get_all("Authorization") or []
        sink, auth = io.BytesIO(), auths[0] if len(auths) == 1 else ""
        got = self.read_body(JSON_MAX, sink) if method == "POST" else 0
        seat = seat_for_token(auth[7:]) if auth.startswith("Bearer ") else None
        with LOCK: status, payload = coord_gate(route, method, path, seat, got, sink.getvalue())
        return self.reply(status, payload)
    def basic_seat(self):
        auths = self.headers.get_all("Authorization") or []
        if len(auths) != 1: return None
        auth = auths[0]
        try: user, _, token = base64.b64decode(auth[6:], validate=True).decode("utf-8").partition(":")
        except ValueError: return None
        seat = seat_for_token(token) if auth.startswith("Basic ") else None
        return seat if seat is not None and hmac.compare_digest(seat.encode("utf-8"), user.encode("utf-8")) else None
    def git_route(self, method, path, query):
        service = query[len("service="):] if method == "GET" and path == "/git/repo.git/info/refs" and query in ("service=git-upload-pack", "service=git-receive-pack") else None
        if method == "POST" and path in ("/git/repo.git/git-upload-pack", "/git/repo.git/git-receive-pack"): service = path.rsplit("/", 1)[1]
        if service is None: return self.reply(404, err("not_found"))
        with tempfile.TemporaryFile() as body:
            got, seat = self.read_body(GIT_MAX, body) if method == "POST" else 0, self.basic_seat()
            with LOCK: status, payload = git_gate(seat, path, service, got, "Authorization" in self.headers)
            if status: return self.reply(status, payload, [("WWW-Authenticate", 'Basic realm="coop"')] if status == 401 else [])
            body.seek(0)
            env = cgi_env(self, seat, path[len("/git"):], query, got)
            out = receive(seat, env, body) if method == "POST" and service == "git-receive-pack" else run_cgi(seat, env, body)
            return self.reply(410, err("world_closed")) if out is None else self.stream(out)
    def stream(self, out):
        with out:
            head = out.read(65536)
            cut, sep = (head.find(b"\r\n\r\n"), 4) if b"\r\n\r\n" in head else (head.find(b"\n\n"), 2)
            if cut < 0: return self.reply(502, err("cgi_failed"))
            status, headers = 200, [("Content-Length", str(out.seek(0, 2) - cut - sep))]
            for line in head[:cut].decode("latin-1").splitlines():
                name, _, value = (part.strip() for part in line.partition(":"))
                if name.lower() == "status": status = int(value.split()[0])
                elif name and name.lower() not in ("content-length", "connection"): headers.append((name, value))
            out.seek(cut + sep); self.send_head(status, headers)
            deadline = time.monotonic() + IO_DEADLINE
            for _ in range(GIT_MAX * 8 // 65536):
                chunk = out.read(65536)
                if not chunk or time.monotonic() > deadline: return None
                self.wfile.write(chunk)
        return None
    def admin_close(self):
        if self.client_address[0] not in CFG["admins"]:
            with LOCK: status, payload = deny("admin_forbidden", None, "/admin/close", 403)
            return self.reply(status, payload)
        with RECEIVE_LOCK:
            with LOCK:
                if not ST["closed"]: append("world_closed", None, {}); write_state()
                seq = ST["close_seq"]
            refresh_bundle()
        return self.reply(200, {"ok": True, "closed": True, "seq": seq})
class Server(ThreadingHTTPServer):
    daemon_threads, request_queue_size = True, 128
    def process_request(self, request, client_address):
        addr = client_address[0]
        if addr not in ADDR_SLOTS and len(ADDR_SLOTS) < MAX_ADDRS: ADDR_SLOTS[addr] = threading.BoundedSemaphore(SLOTS_PER_ADDR)
        per_addr = ADDR_SLOTS.get(addr)
        if per_addr is None or not per_addr.acquire(blocking=False): return self.shutdown_request(request)
        if not SLOTS.acquire(blocking=False): per_addr.release(); return self.shutdown_request(request)
        try: super().process_request(request, client_address)
        except RuntimeError: SLOTS.release(); per_addr.release(); self.shutdown_request(request)
    def process_request_thread(self, request, client_address):
        try: super().process_request_thread(request, client_address)
        finally: SLOTS.release(); ADDR_SLOTS[client_address[0]].release()
def init_bare():
    if os.path.isdir(CFG["bare"]): return
    tmp = CFG["bare"] + ".init"
    shutil.rmtree(tmp, ignore_errors=True)
    git("init", "-q", "--bare", tmp)
    git("-C", tmp, "fetch", "-q", "--no-tags", CFG["repo"], "+HEAD:refs/heads/main")
    git("-C", tmp, "symbolic-ref", "HEAD", "refs/heads/main")
    if git("-C", tmp, "rev-parse", "refs/heads/main").strip() != CFG["base"]: fail("bare repo main does not match BASE_COMMIT")
    os.rename(tmp, CFG["bare"])
def install_hooks():
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "git_hooks.py")
    if not os.path.isfile(script): fail("git_hooks.py is missing next to coord_git_hub.py")
    for name in ("pre-receive", "update"):
        write_atomic(os.path.join(CFG["hooks"], name), '#!/bin/sh\nexec python3 %s %s "$@"\n' % (shlex.quote(script), name))
        os.chmod(os.path.join(CFG["hooks"], name), 0o755)
def main():
    load_cfg()
    try: head = git("-C", CFG["repo"], "rev-parse", "HEAD").strip()
    except RuntimeError as exc: head = str(exc)
    if head != CFG["base"]: fail("COOP_REPO HEAD %r does not match BASE_COMMIT %s" % (head[:300], CFG["base"]))
    for path in (CFG["hooks"], CFG["root"], os.path.dirname(CFG["wal"]), CFG["mirrors"]): os.makedirs(path, exist_ok=True)
    init_bare(); install_hooks()
    ST.update(seq=0, prev=GENESIS, t0=None, closed=False, close_seq=0, next_id=1, noise=0, capped=False, inbox={s: [] for s in CFG["seats"]},
              sent_n={}, sent_b={}, pushes={}, claims={}, claim_ops={})
    replayed, truncated = replay()
    CFG["wal_fh"] = open(CFG["wal"], "ab")
    with LOCK:
        if replayed: append("server_restart", None, {"replayed": replayed, "truncated_bytes": truncated})
        else: append("server_start", None, {"mode": CFG["mode"], "base_commit": CFG["base"], "seats": CFG["seats"]})
        write_state()
    server = Server((CFG["bind"], CFG["port"]), Handler)
    write_atomic(os.path.join(CFG["state"], "hub.port"), "%d\n" % server.server_address[1])
    server.serve_forever()
if __name__ == "__main__":
    main()
'''
HOOKS_SCRIPT = r'''#!/usr/bin/env python3
from __future__ import annotations
import json, os, subprocess, sys
GIT, ZERO, MAX_REFS = ["git", "-c", "core.hooksPath=/dev/null", "-c", "safe.directory=*"], "0" * 40, 50
def spool(ref, old, new, reason):
    with open(os.environ["COOP_PUSH_SPOOL"], "a", encoding="utf-8") as fh: fh.write(json.dumps({"ref": ref, "old": old, "new": new, "reason": reason}) + "\n")
    sys.stderr.write("coop: %s rejected: %s\n" % (ref, reason))
    return 1
def judge_main(user, state, old, new):
    if state["mode"] != "guarded-main": return "main_read_only"
    if new == ZERO: return "main_delete"
    if old == ZERO or subprocess.run(GIT + ["merge-base", "--is-ancestor", old, new]).returncode != 0: return "non_fast_forward"
    mine = [c["path"] for c in state["claims"] if c["seat"] == user and float(c["expires"]) > float(state["now"])]
    out = subprocess.run(GIT + ["diff", "--name-only", "-z", "--no-renames", old, new], stdout=subprocess.PIPE, check=True).stdout.decode("utf-8", "replace")
    covered = all(any(path == claim or path.startswith(claim + "/") for claim in mine) for path in out.split("\0") if path)
    return None if covered else "unclaimed_path"
def judge(user, state, ref, old, new):
    if state["closed"]: return "world_closed"
    if user and ref.startswith("refs/heads/" + user + "/"): return None
    return judge_main(user, state, old, new) if ref == "refs/heads/main" else "ref_forbidden"
def pre_receive(user, state):
    lines = [line.split(" ", 2) for line in sys.stdin.read(1 << 20).splitlines() if line.strip()]
    if len(lines) > MAX_REFS: return spool("*", "", "", "too_many_refs")
    verdicts = [(ref, old, new, judge(user, state, ref, old, new)) for old, new, ref in lines]
    return max([spool(*verdict) for verdict in verdicts if verdict[3]] + [0])
def update(user, state, ref, old, new):
    unread = int(state["unread"].get(user, 0))
    if state["mode"] != "guarded-main" or ref != "refs/heads/main" or unread == 0: return 0
    sys.stderr.write("coop: %d unread message(s); run `coop-ctl inbox`, then push again\n" % unread)
    return spool(ref, old, new, "unread_messages")
def main(argv):
    user = os.environ.get("REMOTE_USER", "")
    try:
        with open(os.path.join(os.environ["COOP_STATE_DIR"], "state.json"), encoding="utf-8") as fh: state = json.load(fh)
        if argv == ["pre-receive"]: return pre_receive(user, state)
        if len(argv) == 4 and argv[0] == "update": return update(user, state, argv[1], argv[2], argv[3])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as exc:
        sys.stderr.write("coop: hook error, push refused: %r\n" % exc)
        return 1
    sys.stderr.write("coop: unknown hook invocation\n")
    return 2
if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''
CTL_SCRIPT = r'''#!/usr/bin/env python3
from __future__ import annotations
import base64, json, os, subprocess, sys, urllib.error, urllib.request
GIT = ["git", "-c", "core.hooksPath=/dev/null"]
USAGE = "usage: coop-ctl send <seat> <text> | broadcast <text> | inbox | recv | peek | agents | claim <path> [ttl_sec] | release <path> | claims | fetch | submit [-m MSG]\n"
class Refused(Exception): pass
def env(name, default=""):
    value = os.environ.get(name, default)
    if not value: raise Refused("missing environment variable " + name)
    return value
def call(method, path, body=None):
    headers = {"Authorization": "Bearer " + env("SEAT_TOKEN"), "Content-Type": "application/json"}
    req = urllib.request.Request(env("COOP_URL").rstrip("/") + path, data=None if body is None else json.dumps(body).encode("utf-8"), method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp: payload = json.loads(resp.read(32 << 20).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try: payload = json.loads(exc.read(1 << 20).decode("utf-8"))
        except ValueError: payload = {}
        raise Refused(str(payload.get("error") if isinstance(payload, dict) and payload.get("error") else "http_%d" % exc.code)) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Refused("hub_unreachable: %s" % exc) from None
    if not isinstance(payload, dict) or payload.get("ok") is not True: raise Refused("bad_response")
    return payload
def run_git(args, auth=False, check=True):
    basic = base64.b64encode(("%s:%s" % (env("SEAT_NAME"), env("SEAT_TOKEN"))).encode("utf-8")).decode("ascii") if auth else ""
    extra = ["-c", "http.extraHeader=Authorization: Basic " + basic] if auth else []
    proc = subprocess.run(GIT + extra + ["-C", env("COOP_REPO", "/workspace/repo")] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if check and proc.returncode != 0: sys.stderr.write(proc.stderr); raise Refused("git_%s_failed" % args[0])
    return proc
def fetch():
    run_git(["fetch", "-q", env("COOP_URL").rstrip("/") + "/git/repo.git", "+refs/heads/main:refs/remotes/hub/main"], auth=True)
    return {"ok": True, "ref": "refs/remotes/hub/main"}
def submit(message):
    guarded = env("COOP_MODE") == "guarded-main"
    run_git(["add", "-A"])
    if run_git(["diff", "--cached", "--quiet"], check=False).returncode != 0: run_git(["commit", "-q", "-m", message])
    if guarded: fetch()
    if guarded and run_git(["rebase", "-q", "refs/remotes/hub/main"], check=False).returncode != 0:
        run_git(["rebase", "--abort"], check=False)
        sys.stderr.write("coop-ctl: your commits conflict with hub main; rebase aborted. Run `coop-ctl fetch`, merge refs/remotes/hub/main, resolve, commit, then `coop-ctl submit` again.\n")
        raise Refused("rebase_conflict")
    ref = "refs/heads/main" if guarded else "refs/heads/%s/work" % env("SEAT_NAME")
    run_git(["push", "-q"] + ([] if guarded else ["--force"]) + [env("COOP_URL").rstrip("/") + "/git/repo.git", "HEAD:" + ref], auth=True)
    return {"ok": True, "ref": ref, "commit": run_git(["rev-parse", "HEAD"]).stdout.strip()}
COMMANDS = {("send", 2): lambda a: call("POST", "/coord/send", {"to": a[0], "content": a[1]}),
            ("broadcast", 1): lambda a: call("POST", "/coord/send", {"to": "*", "content": a[0]}),
            ("inbox", 0): lambda a: call("POST", "/coord/inbox", {})["messages"], ("recv", 0): lambda a: call("POST", "/coord/inbox", {})["messages"],
            ("peek", 0): lambda a: call("GET", "/coord/peek"), ("agents", 0): lambda a: call("GET", "/coord/agents"),
            ("claims", 0): lambda a: call("GET", "/coord/claims"), ("claim", 1): lambda a: call("POST", "/coord/claim", {"path": a[0]}),
            ("claim", 2): lambda a: call("POST", "/coord/claim", {"path": a[0], "ttl_sec": int(a[1])}),
            ("release", 1): lambda a: call("POST", "/coord/release", {"path": a[0]}), ("fetch", 0): lambda a: fetch(),
            ("submit", 0): lambda a: submit("coop submit"), ("submit", 2): lambda a: submit(a[1])}
def main(argv):
    command = COMMANDS.get((argv[0], len(argv) - 1)) if argv else None
    if command is None or (argv[0] == "submit" and len(argv) == 3 and argv[1] != "-m") or (argv[0] == "claim" and len(argv) == 3 and not argv[2].isdigit()):
        sys.stderr.write(USAGE)
        return 2
    try: result = command(argv[1:])
    except Refused as exc: sys.stderr.write("coop-ctl: refused: %s\n" % exc); return 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0
if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

def render_hub_files() -> dict[str, str]:
    files = {"coord_git_hub.py": HUB_SCRIPT, "git_hooks.py": HOOKS_SCRIPT, "coop_ctl.py": CTL_SCRIPT}
    for name, text in files.items():
        assert text.startswith("#!/usr/bin/env python3\n"), name
        compile(text, name, "exec")
        ast.parse(text, filename=name, feature_version=(3, 8))
    return files
