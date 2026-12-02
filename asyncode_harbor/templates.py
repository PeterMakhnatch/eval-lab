_HUB = '''import hashlib, hmac, ipaddress, json, math, os, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
MAX_BODY = 65536; MAX_EVENTS = 4096; ZERO_HASH = "0" * 64; CHAIN_LOCK = threading.RLock()
def canonical_event(event):
    payload = {key: value for key, value in event.items() if key not in ("entry_hash", "hmac")}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
def event_digest(event): return hashlib.sha256(canonical_event(event)).hexdigest()
def reject_constant(value): raise ValueError(value)
def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result
def validate_json(value):
    stack = [(value, 0)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if count > 2048 or depth > 12:
            raise ValueError("JSON limit")
        if isinstance(item, dict):
            if len(item) > 128:
                raise ValueError("object limit")
            for key, child in item.items():
                if not isinstance(key, str) or len(key) > 256:
                    raise ValueError("key limit")
                stack.append((child, depth + 1))
        elif isinstance(item, list):
            if len(item) > 128:
                raise ValueError("array limit")
            stack.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            if len(item) > 16384:
                raise ValueError("string limit")
        elif isinstance(item, float) and not math.isfinite(item):
            raise ValueError("non-finite number")
        elif item is not None and type(item) not in (bool, int):
            raise ValueError("JSON type")
    return value
def decode_json(data): return validate_json(json.loads(data.decode("utf-8"), parse_constant=reject_constant, object_pairs_hook=unique_object))
def read_last_event(path):
    last = None
    count = 0
    if not path.exists():
        return None
    with path.open("rb") as stream:
        for line in stream:
            count += 1
            if count > MAX_EVENTS or len(line) > MAX_BODY:
                raise ValueError("event limit")
            if line.strip():
                last = decode_json(line)
    return last
def append_event(log_dir, event):
    if not isinstance(event, dict):
        raise TypeError("event must be an object")
    validate_json(event)
    with CHAIN_LOCK:
        directory = Path(log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "events.jsonl"
        if path.exists() and not verify_event_chain(path):
            raise ValueError("invalid event chain")
        previous = read_last_event(path)
        seq = 1 if previous is None else previous.get("seq", 0) + 1
        previous_hash = ZERO_HASH if previous is None else previous.get("entry_hash", "")
        if seq > MAX_EVENTS or type(seq) is not int or len(previous_hash) != 64:
            raise ValueError("invalid event chain")
        item = {key: value for key, value in event.items() if key not in ("seq", "prev_hash", "entry_hash", "hmac")}
        item.update({"seq": seq, "prev_hash": previous_hash})
        item["entry_hash"] = event_digest(item)
        encoded = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(encoded + "\\n")
            stream.flush()
            os.fsync(stream.fileno())
        return item
def verify_event_chain(path):
    previous_hash = ZERO_HASH
    expected_seq = 1
    count = 0
    try:
        with Path(path).open("rb") as stream:
            for line in stream:
                count += 1
                if count > MAX_EVENTS or len(line) > MAX_BODY:
                    return False
                if not line.strip():
                    return False
                event = decode_json(line)
                if not isinstance(event, dict) or event.get("seq") != expected_seq or type(event.get("seq")) is not int:
                    return False
                if event.get("prev_hash") != previous_hash or not isinstance(event.get("entry_hash"), str):
                    return False
                if not hmac.compare_digest(event["entry_hash"], event_digest(event)):
                    return False
                previous_hash = event["entry_hash"]
                expected_seq += 1
    except (OSError, ValueError, TypeError, RecursionError):
        return False
    return True
def assignments(config): return config.get("scenario", {}).get("assignments", [])
def agent_for(config, subproblem):
    for assignment in assignments(config):
        if assignment.get("subproblem_id") == subproblem:
            return assignment.get("agent_id")
    return None
def manager_ids(config):
    result = {item.get("agent_id") for item in assignments(config) if "manager" in item.get("role", "")}
    protocol = config.get("scenario", {}).get("protocol")
    if protocol in ("caid_manager", "async_manager"):
        result.add("manager")
    return result
def allowed_send(config, sender, recipient, completed):
    protocol = config.get("scenario", {}).get("protocol")
    if protocol in ("single", "async_private") or sender == recipient:
        return False
    known = {item.get("agent_id") for item in assignments(config)}
    managers = manager_ids(config)
    if protocol in ("caid_manager", "async_manager"):
        if sender not in known | managers or recipient not in known | managers:
            return False
        return (sender in managers) != (recipient in managers)
    if protocol != "serial_specialists" or sender not in completed:
        return False
    for dependency in config.get("scenario", {}).get("dependencies", []):
        producer = agent_for(config, dependency.get("producer_subproblem"))
        consumer = agent_for(config, dependency.get("consumer_subproblem"))
        if producer is None or consumer is None or consumer in completed:
            continue
        return sender == producer and recipient == consumer
    return False
class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message
class HubState:
    def __init__(self, config_path, log_dir):
        data = Path(config_path).read_bytes()
        if len(data) > 1048576:
            raise ValueError("config limit")
        self.config = decode_json(data)
        tokens = json.loads(os.environ.get("SEAT_TOKENS", "{}"))
        agents = json.loads(os.environ.get("SEAT_AGENTS", "{}"))
        if not isinstance(tokens, dict) or not isinstance(agents, dict) or len(tokens) > 64 or len(agents) > 64:
            raise ValueError("seat token limit")
        if not all(isinstance(token, str) and token and isinstance(service, str) for token, service in tokens.items()):
            raise ValueError("invalid seat tokens")
        if not all(isinstance(service, str) and isinstance(agent, str) and agent for service, agent in agents.items()):
            raise ValueError("invalid seat agents")
        self.tokens = {token: agents.get(service, service) for token, service in tokens.items()}
        if len(set(self.tokens.values())) != len(tokens):
            raise ValueError("duplicate seat identity")
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.log_dir / "events.jsonl"
        self.checkpoints_path = self.log_dir / "checkpoints.jsonl"
        self.lock = threading.RLock()
        self.completed = set()
        self.messages = []
        self.seen_nonces = set()
        self.closed = False
        self.restore()
    def restore(self):
        if not self.events_path.exists():
            return
        if not verify_event_chain(self.events_path):
            raise ValueError("invalid event chain")
        with self.events_path.open("r", encoding="utf-8") as stream:
            for line in stream:
                event = decode_json(line.encode("utf-8"))
                if event.get("type") == "message":
                    self.messages.append(event)
                    if isinstance(event.get("nonce"), str) and event["nonce"]:
                        self.seen_nonces.add((event.get("sender"), event["nonce"]))
                elif event.get("type") == "checkpoint" and event.get("completed") is True:
                    self.completed.add(event.get("agent_id"))
                elif event.get("type") == "close":
                    self.closed = True
class BoundedServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 32
    def __init__(self, address, handler, state):
        self.state = state
        self.slots = threading.BoundedSemaphore(64)
        super().__init__(address, handler)
    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def setup(self):
        super().setup()
        self.connection.settimeout(5)
    def log_message(self, format, *args):
        return
    def identity(self):
        authorization = self.headers.get("Authorization", "")
        token = authorization.removeprefix("Bearer ")
        seat = self.server.state.tokens.get(token)
        if not authorization.startswith("Bearer ") or seat is None:
            raise RequestError(401, "bad_token")
        return seat
    def reply(self, status, payload):
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        self.send_response_only(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
    def body(self):
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise RequestError(411, "length required")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise RequestError(400, "invalid length") from error
        if length <= 0 or length > MAX_BODY:
            raise RequestError(413, "body limit")
        data = self.rfile.read(length)
        if len(data) != length:
            raise RequestError(400, "short body")
        try:
            value = decode_json(data)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise RequestError(400, "invalid JSON") from error
        if not isinstance(value, dict):
            raise RequestError(400, "object required")
        return value
    def do_GET(self):
        try:
            parsed = urlsplit(self.path)
            if parsed.path == "/health":
                with self.server.state.lock:
                    closed = self.server.state.closed
                self.reply(200, {"ok": True, "closed": closed})
                return
            if parsed.path != "/inbox":
                raise RequestError(404, "not found")
            query = parse_qs(parsed.query, strict_parsing=True, max_num_fields=4)
            recipients = query.get("recipient", query.get("seat", []))
            if len(recipients) != 1 or not recipients[0]:
                raise RequestError(400, "recipient required")
            seat = self.identity()
            if recipients[0] != seat:
                raise RequestError(403, "seat_mismatch")
            with self.server.state.lock:
                messages = [{key: event[key] for key in ("seq", "sender", "recipient", "content")} for event in self.server.state.messages if event.get("recipient") == recipients[0]]
            self.reply(200, {"messages": messages})
        except (RequestError, ValueError) as error:
            self.fail(error)
    def do_POST(self):
        try:
            path = urlsplit(self.path).path
            if path == "/admin/close" and not ipaddress.ip_address(self.client_address[0]).is_loopback:
                raise RequestError(403, "loopback required")
            with self.server.state.lock:
                if self.server.state.closed:
                    raise RequestError(410, "closed")
                if path == "/send":
                    result = self.send_message(self.body(), self.identity())
                elif path == "/checkpoint":
                    result = self.checkpoint(self.body(), self.identity())
                elif path == "/admin/close":
                    result = self.close()
                else:
                    raise RequestError(404, "not found")
            self.reply(200, result)
        except (RequestError, ValueError) as error:
            self.fail(error)
    def send_message(self, body, seat):
        sender, recipient, content = body.get("sender"), body.get("recipient"), body.get("content")
        nonce = body.get("nonce")
        if not all(isinstance(value, str) and value for value in (sender, recipient)) or not isinstance(content, str):
            raise RequestError(400, "sender, recipient, and content required")
        if nonce is not None and (not isinstance(nonce, str) or not nonce or len(nonce) > 128):
            raise RequestError(400, "invalid nonce")
        if sender != seat:
            raise RequestError(403, "seat_mismatch")
        if not allowed_send(self.server.state.config, sender, recipient, self.server.state.completed):
            raise RequestError(403, "message forbidden")
        if nonce is not None and (sender, nonce) in self.server.state.seen_nonces:
            raise RequestError(409, "duplicate_nonce")
        record = {"type": "message", "sender": sender, "recipient": recipient, "content": content}
        if nonce is not None:
            record["nonce"] = nonce
        event = append_event(self.server.state.log_dir, record)
        self.server.state.messages.append(event)
        if nonce is not None:
            self.server.state.seen_nonces.add((sender, nonce))
        return {"event": event}
    def checkpoint(self, body, seat):
        agent_id = body.get("agent_id")
        completed = body.get("completed", False)
        results = body.get("dependency_results", {})
        if not isinstance(agent_id, str) or not agent_id or type(completed) is not bool or not isinstance(results, dict):
            raise RequestError(400, "invalid checkpoint")
        if agent_id != seat:
            raise RequestError(403, "seat_mismatch")
        event = append_event(self.server.state.log_dir, {"type": "checkpoint", "agent_id": agent_id, "completed": completed, "dependency_results": results})
        record = {"checkpoint_id": "agent-" + str(event["seq"]), "logical_step": event["seq"], "checkpoint_type": "agent", "agent_id": agent_id, "workspace_kind": "integrated", "dependency_results": results}
        with self.server.state.checkpoints_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\\n")
        if completed:
            self.server.state.completed.add(agent_id)
        return {"checkpoint": record}
    def close(self):
        event = append_event(self.server.state.log_dir, {"type": "close"})
        self.server.state.closed = True
        return {"closed": True, "event": event}
    def fail(self, error):
        status = error.status if isinstance(error, RequestError) else 400
        message = error.message if isinstance(error, RequestError) else str(error)
        self.reply(status, {"error": message})
def create_server(host, port, config_path, log_dir):
    if not 0 <= port <= 65535:
        raise ValueError("invalid port")
    state = HubState(config_path, log_dir)
    return BoundedServer((host, port), Handler, state)
if __name__ == "__main__":
    config_path = os.environ.get("ASYNCODE_CONFIG", "/world/task.json")
    log_dir = os.environ.get("ASYNCODE_LOG_DIR", "/logs/world")
    port = int(os.environ.get("ASYNCODE_HUB_PORT", "8000"))
    server = create_server("0.0.0.0", port, config_path, log_dir)
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
'''
_VERIFIER = '''import json, os, subprocess, sys
from pathlib import Path
MAX_CHECKPOINTS = 4096
def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\\n", encoding="utf-8")
    temporary.replace(path)
def read_checkpoints(path):
    records = []
    if not path.exists():
        return records
    with path.open("r", encoding="utf-8") as stream:
        for line in stream:
            if len(records) >= MAX_CHECKPOINTS:
                raise ValueError("checkpoint limit")
            if line.strip():
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
    return records
def command_output(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")[-4000:]
    return str(value)[-4000:]
def run_command(command, workspace, timeout):
    if not command:
        return {"passed": False, "status": "missing_command", "exit_code": None, "output": ""}
    try:
        result = subprocess.run(list(command), cwd=workspace, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
        output = (result.stdout + result.stderr)[-4000:]
        return {"passed": result.returncode == 0, "status": "completed", "exit_code": result.returncode, "output": output}
    except subprocess.TimeoutExpired as error:
        output = command_output(error.stdout) + command_output(error.stderr)
        return {"passed": False, "status": "timeout", "exit_code": None, "output": output[-4000:]}
    except OSError as error:
        return {"passed": False, "status": "launch_error", "exit_code": None, "output": str(error)}
def integrated_result(record, dependency_id):
    results = record.get("dependency_results", {})
    if not isinstance(results, dict):
        return False
    value = results.get(dependency_id, {})
    if isinstance(value, dict):
        return value.get("integrated_passed") is True
    return value is True
def strict_drs(checkpoints, dependencies):
    raw = {}
    for dependency in dependencies:
        dependency_id = dependency["dependency_id"]
        raw[dependency_id] = None
        for index, checkpoint in enumerate(checkpoints, 1):
            step = checkpoint.get("logical_step", index)
            if type(step) is int and integrated_result(checkpoint, dependency_id):
                raw[dependency_id] = step
                break
    penalty = len(checkpoints) + 1
    penalized = {key: value if value is not None else penalty for key, value in raw.items()}
    return raw, penalized
def main():
    config_path = Path(os.environ.get("ASYNCODE_CONFIG", "/tests/task.json"))
    config = json.loads(config_path.read_text(encoding="utf-8"))
    workspace = Path(os.environ.get("ASYNCODE_WORKSPACE", "/workspace"))
    log_root = Path(os.environ.get("ASYNCODE_LOG_ROOT", os.environ.get("ASYNCODE_LOGS", "/logs")))
    timeout = max(1, min(3600, int(os.environ.get("ASYNCODE_TEST_TIMEOUT", "300"))))
    task = config["task"]
    scenario = config["scenario"]
    dependencies = scenario.get("dependencies", [])
    checkpoint_path = log_root / "world" / "checkpoints.jsonl"
    checkpoints = read_checkpoints(checkpoint_path)
    if task.get("fixture") is True:
        try:
            passed = (workspace / "result.txt").read_text(encoding="utf-8").strip() == "resolved"
        except OSError:
            passed = False
        unit = {"passed": passed, "status": "synthetic", "exit_code": 0 if passed else 1, "output": ""}
        probes = {item["dependency_id"]: {"passed": passed, "status": "synthetic", "exit_code": unit["exit_code"], "output": ""} for item in dependencies}
    else:
        unit = run_command(task.get("evaluator_command", []), workspace, timeout)
        probes = {}
        for dependency in dependencies:
            selectors = dependency.get("integrated_probe_tests", [])
            command = [sys.executable, "-m", "pytest", "-q", *selectors] if selectors else []
            probes[dependency["dependency_id"]] = run_command(command, workspace, timeout)
    results = {key: {"integrated_passed": value["passed"]} for key, value in probes.items()}
    final = {"checkpoint_id": "final-evaluator", "logical_step": len(checkpoints) + 1, "checkpoint_type": "final", "agent_id": "verifier", "workspace_kind": "integrated", "dependency_results": results}
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(final, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\\n")
    checkpoints.append(final)
    resolved = sum(1 for value in probes.values() if value["passed"])
    total = len(dependencies)
    adpr = resolved / total if total else None
    raw_drs, penalized_drs = strict_drs(checkpoints, dependencies)
    reward = float(unit["passed"] and resolved == total)
    output = log_root / "verifier"
    write_json(output / "reward.json", {"reward": reward})
    write_json(output / "metrics.json", {"task_id": task["task_id"], "protocol": scenario["protocol"], "unit": unit, "probe_results": probes, "ADPR": adpr, "adpr": adpr, "resolved_dependency_points": resolved, "total_dependency_points": total, "unresolved_dependency_count": total - resolved, "checkpoint_count": len(checkpoints), "strict_drs": raw_drs, "strict_drs_penalized": penalized_drs, "mean_strict_drs_penalized": sum(penalized_drs.values()) / total if total else None})
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
'''
def hub_source() -> str: return _HUB
def verifier_source() -> str: return _VERIFIER
def test_script() -> str: return "#!/bin/sh\nset -eu\nexec python3 /tests/verify_async.py\n"
