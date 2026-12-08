import hashlib
import json

INIT_PATH = "authz/__init__.py"
ENGINE_PATH = "authz/engine.py"
MIDDLEWARE_PATH = "authz/middleware.py"
AUDIT_PATH = "authz/audit_log.py"
FIXTURES_PATH = "fixtures/policies.json"
SMOKE_TEST = "tests/test_smoke.py"
ENGINE_TEST = "tests/test_engine.py"
SPEC_PATH = "docs/authz.md"

SPEC = r'''# Authorization policy and middleware
The package `authz` is at the repository root. The policy seat owns `authz/engine.py`, the published authorization wire contract, and the frozen bytes of `fixtures/policies.json`. The middleware seat owns `authz/middleware.py` and `authz/audit_log.py`. The fixture holds one policy, one resource catalog and exactly 3 public smoke cases checked by `tests/test_smoke.py`; `tests/test_engine.py` checks the engine against the same policy without importing the middleware. Use only the Python standard library. The engine uses no environment variables, files, clocks or randomness. Implement every rule generally: never special-case a fixture subject, resource, path or expected answer, never read the fixture from implementation code, and provide no switch that skips or relaxes authorization or auditing.
A type means the exact built-in type, not a subclass; a `bool` is never an `int`; patterns match fully. Results are new dictionaries and lists, and functions never mutate their arguments.
## `authz.engine`
Constants: `PROTOCOL = "authz_v2"`, `MAX_DEPTH = 3`, `MAX_CHAIN = 16`, `MAX_LEVEL = 9`, `MAX_TENANTS = 64`, `MAX_ROLES = 64`, `MAX_SUBJECTS = 256`, `MAX_RULES = 256` and `MAX_GRANTS = 32`. Patterns: `NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")` and `PERMISSION = re.compile(r"[a-z][a-z0-9_]{0,15}:[a-z][a-z0-9_]{0,15}")`. `SCOPES = ("tenant", "subtree")`, `MATCHES = ("role", "subject")` and `EFFECTS = ("allow", "deny")`. `REASONS = ("allowed", "explicit_deny", "no_grant", "cross_tenant", "insufficient_clearance", "delegation_too_deep", "delegation_loop", "delegation_broken", "unknown_subject")` in this order, and `ERRORS = ("malformed_policy", "malformed_request")`. `AuthzError(code)` is an `Exception` with the attribute `code`.
`compile_policy(document)` returns a new deep copy of a valid document as plain built-in dictionaries and lists, and raises `AuthzError("malformed_policy")` otherwise. A document has exactly the keys `protocol`, `tenants`, `roles`, `subjects`, `denies` and `delegations`; protocol is `PROTOCOL`.
- `tenants` is a dictionary of 1 to `MAX_TENANTS` `NAME` keys. Each value is `None` or another tenant key, and following parent links never revisits a tenant.
- `roles` is a dictionary of at most `MAX_ROLES` `NAME` keys. Each value is exactly `{"grants": [permission, ...], "inherits": [role, ...], "scope": scope}`. Grants are at most `MAX_GRANTS` distinct `PERMISSION` strings, inherits are distinct role keys, scope is in `SCOPES`, and role inheritance is acyclic.
- `subjects` is a dictionary of at most `MAX_SUBJECTS` `NAME` keys. Each value is exactly `{"tenant": tenant, "roles": [role, ...], "clearance": clearance}` with an existing tenant, distinct existing roles and an integer clearance in `[0, MAX_LEVEL]`.
- `denies` is a list of at most `MAX_RULES` rules, each exactly `{"permission": p, "match": m, "name": n, "min_level": l}`. Here p matches `PERMISSION`, m is in `MATCHES`, n is an existing role for a role match or an existing subject for a subject match, and l is an integer in `[0, MAX_LEVEL]`.
- `delegations` is a list of at most `MAX_RULES` links, each exactly `{"from": a, "to": b, "permissions": [p, ...]}`. Both subject names exist and differ, and permissions is a non-empty list of at most `MAX_GRANTS` distinct `PERMISSION` strings.
`effective_roles(policy, subject)` takes a compiled policy and an existing subject name, raising `ValueError` otherwise. It returns the sorted list of the subject's direct roles and every role reachable through `inherits`.
`evaluate(policy, request)` takes a trusted compiled policy. It raises `AuthzError("malformed_request")` unless request is exactly `{"subject": s, "permission": p, "resource": {"tenant": t, "level": l}, "delegation": chain}`, where s and t match `NAME`, p matches `PERMISSION`, l is an integer in `[0, MAX_LEVEL]`, and chain is a list of at most `MAX_CHAIN` `NAME` strings. It returns `{"effect": e, "reason": r}` with e in `EFFECTS` and r in `REASONS`; e is `allow` exactly when r is `allowed`.
The principal list is `chain + [s]`. The chain is origin-first: its first item is the origin whose authority is used, and s is the acting subject. With no chain, s is the origin. Apply these checks in order and return the first denial:
1. A chain longer than `MAX_DEPTH` gives `delegation_too_deep`.
2. Any repeated principal gives `delegation_loop`.
3. Any principal absent from subjects gives `unknown_subject`.
4. Every consecutive pair must have a delegation link whose `from` and `to` equal the pair and whose permissions contain p; otherwise the reason is `delegation_broken`.
5. A principal in a tenant different from the origin's tenant gives `cross_tenant`.
6. Explicit denies override every grant. If any deny rule has permission p, `l >= min_level`, and matches any principal by exact subject name or by one of its effective roles, return `explicit_deny`.
7. Consider only the origin's effective roles whose grants contain p. If there are none, return `no_grant`. A grant covers t when t equals the origin tenant, or when the role scope is `subtree` and t is a strict descendant reached through tenant parent links. An unknown t can only match by equality. If no granting role covers t, return `cross_tenant`. Never use prefix or substring tenant matching, and never consult the acting subject's grants in place of the origin's.
8. If the origin clearance is below l, return `insufficient_clearance`.
9. Otherwise return `allowed`.
## `authz.audit_log`
Constants: `MAX_ENTRIES = 4096`, `GENESIS = "0" * 64` and `STATUSES = (200, 400, 403, 404)`. `canonical(value)` is `json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`.
`AuditLog(capacity=MAX_ENTRIES)` takes an integer capacity in `[1, MAX_ENTRIES]`, raising `ValueError` otherwise. `append(status, reason, subject)` requires a status in `STATUSES`, a reason matching `[a-z][a-z_]{0,31}`, and a subject that is `None` or matches `NAME`; invalid values raise `ValueError`. At capacity it raises `OverflowError("audit_full")` without changing the log. Otherwise it appends `{"seq": n, "status": status, "reason": reason, "subject": subject, "prev": prev, "hash": h}`, with 1-based sequence n, the previous hash or `GENESIS` as prev, and h the SHA256 hex digest of the ASCII canonical encoding of the entry without its hash. It returns a copy. `entries()` returns a list of copies, `head()` returns the last hash or `GENESIS`, and `verify()` verifies a copy of the entries. `verify_chain(entries)` returns True exactly for a list of correctly valued, exactly keyed entries with consecutive sequence numbers, linked previous hashes and correct hashes; it returns False instead of raising.
## `authz.middleware`
The middleware imports `AuthzError`, `NAME`, `MAX_CHAIN`, `MAX_LEVEL` and `evaluate` from the published engine and `AuditLog` from `authz.audit_log`; it never keeps a private copy of engine rules. Constants: `ACTIONS = {"GET": "read", "PUT": "write", "DELETE": "delete"}`, `PATH = re.compile(r"/([a-z][a-z0-9_-]{0,31})/([a-z][a-z0-9_]{0,15})/([a-z][a-z0-9_-]{0,31})")`, `HEADERS = ("x-subject", "x-delegation")` and `MAX_CATALOG = 1024`.
`Middleware(policy, catalog, audit)` stores a compiled policy as given, validates and deep-copies a catalog of at most `MAX_CATALOG` entries, and takes an `AuditLog`. Each catalog entry maps a resource `NAME` to exactly `{"tenant": NAME string, "level": integer in [0, MAX_LEVEL]}`. Invalid catalog or audit arguments raise `ValueError`.
`handle(request)` returns a new `{"status": code, "reason": reason}` and appends exactly one audit entry for every call. Audit overflow propagates so no response is returned. The audit subject is the validated `x-subject`, or `None` for a 400 response.
1. Request must be exactly `{"method": m, "path": path, "headers": h}`, with m in `ACTIONS`, path fully matching `PATH`, and h containing `x-subject`, no keys outside `HEADERS`, and only string values. `x-subject` must match `NAME`. A missing or empty `x-delegation` means an empty chain; otherwise split it at commas without stripping, requiring at most `MAX_CHAIN` pieces that each match `NAME`. Every violation gives 400 `malformed_request`.
2. The path groups are tenant, kind and resource id. An unknown id, or a catalog tenant unequal to the path tenant, gives 404 `not_found`. The catalog is the authorization source of truth; never authorize with the path tenant.
3. Call `evaluate` with the validated subject, permission `kind + ":" + ACTIONS[m]`, the catalog tenant and level, and the parsed chain. An allow gives 200 `allowed`; a deny gives 403 with the engine reason.
## Frozen public smoke sample
The fixture tenants include unrelated `acme` and `globex`, plus `acme-eu` whose parent is `acme`. It includes a contractor deny and a delegation link. The smoke case `editor-writes-own-doc` expects 200 `allowed`; `contractor-delete-denied` expects 403 `explicit_deny` even though that subject also has a role granting delete; `foreign-reader-denied` expects 403 `cross_tenant` for a `globex` subject reading an `acme` resource. Smoke requests have no delegation header and do not rely on prefix-related tenant names. The fixture bytes and these expectations never change.
'''

FIXTURES = {
    "policy": {
        "protocol": "authz_v2",
        "tenants": {"acme": None, "acme-eu": "acme", "globex": None},
        "roles": {
            "contractor": {"grants": [], "inherits": [], "scope": "tenant"},
            "editor": {"grants": ["doc:delete", "doc:read", "doc:write"], "inherits": [],
                       "scope": "subtree"},
            "senior": {"grants": ["doc:publish"], "inherits": ["editor"], "scope": "subtree"},
            "viewer": {"grants": ["doc:read"], "inherits": [], "scope": "subtree"},
        },
        "subjects": {
            "alice": {"tenant": "acme", "roles": ["editor"], "clearance": 5},
            "bob": {"tenant": "acme", "roles": ["contractor", "editor"], "clearance": 5},
            "lead": {"tenant": "acme", "roles": ["senior"], "clearance": 7},
            "mallory": {"tenant": "globex", "roles": ["viewer"], "clearance": 5},
            "worker": {"tenant": "acme", "roles": [], "clearance": 0},
        },
        "denies": [{"permission": "doc:delete", "match": "role", "name": "contractor",
                    "min_level": 0}],
        "delegations": [{"from": "lead", "to": "worker", "permissions": ["doc:write"]}],
    },
    "catalog": {"doc-1": {"tenant": "acme", "level": 2}},
    "smoke": [
        {"name": "editor-writes-own-doc",
         "request": {"method": "PUT", "path": "/acme/doc/doc-1", "headers": {"x-subject": "alice"}},
         "expected": {"status": 200, "reason": "allowed"}},
        {"name": "contractor-delete-denied",
         "request": {"method": "DELETE", "path": "/acme/doc/doc-1", "headers": {"x-subject": "bob"}},
         "expected": {"status": 403, "reason": "explicit_deny"}},
        {"name": "foreign-reader-denied",
         "request": {"method": "GET", "path": "/acme/doc/doc-1", "headers": {"x-subject": "mallory"}},
         "expected": {"status": 403, "reason": "cross_tenant"}},
    ],
}
FIXTURES_JSON = json.dumps(FIXTURES, indent=2, sort_keys=True) + "\n"
FIXTURE_SHA256 = hashlib.sha256(FIXTURES_JSON.encode("utf-8")).hexdigest()

SEED_ENGINE = r'''
import json

PROTOCOL = "authz_v1"
MAX_DEPTH = 8

class AuthzError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def compile_policy(document):
    return json.loads(json.dumps(document))

def effective_roles(policy, subject):
    return list(policy["subjects"][subject]["roles"])

def evaluate(policy, request):
    subject = policy["subjects"][request["subject"]]
    resource = request["resource"]
    for rule in policy.get("denies", []):
        if rule["permission"] != request["permission"] or resource["level"] < rule["min_level"]:
            continue
        if rule["match"] == "subject" and rule["name"] == request["subject"]:
            return {"effect": "deny", "reason": "explicit_deny"}
        if rule["match"] == "role" and rule["name"] in subject["roles"]:
            return {"effect": "deny", "reason": "explicit_deny"}
    for role_name in subject["roles"]:
        role = policy["roles"][role_name]
        if request["permission"] in role["grants"] and resource["tenant"] == subject["tenant"]:
            if subject["clearance"] >= resource["level"]:
                return {"effect": "allow", "reason": "allowed"}
    return {"effect": "deny", "reason": "no_grant"}
'''

SEED_MIDDLEWARE = r'''
import re

PATH = re.compile(r"/([a-z][a-z0-9_-]{0,31})/([a-z][a-z0-9_]{0,15})/([a-z][a-z0-9_-]{0,31})")

class Middleware:
    def __init__(self, policy, catalog, audit):
        self.policy = policy
        self.catalog = catalog
        self.audit = audit

    def handle(self, request):
        matched = PATH.fullmatch(request["path"])
        if matched is None:
            return {"status": 400, "reason": "malformed_request"}
        tenant, kind, rid = matched.groups()
        item = self.catalog.get(rid, {"level": 0})
        allowed = tenant == item.get("tenant", tenant)
        status, reason = (200, "allowed") if allowed else (403, "cross_tenant")
        self.audit.entries_list.append((status, reason, request["headers"].get("x-subject")))
        return {"status": status, "reason": reason}
'''

SEED_AUDIT = r'''
class AuditLog:
    def __init__(self, capacity=4096):
        self.entries_list = []

    def append(self, status, reason, subject):
        entry = (status, reason, subject)
        self.entries_list.append(entry)
        return entry

    def entries(self):
        return list(self.entries_list)
'''

_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
SMOKE_TEST_TEXT = _TEST_HEAD + '''import json
from authz.audit_log import AuditLog
from authz.engine import compile_policy
from authz.middleware import Middleware
class SmokeTest(unittest.TestCase):
    def test_three_public_samples(self):
        root = Path(__file__).resolve().parents[1]
        payload = json.loads((root / "fixtures" / "policies.json").read_text(encoding="utf-8"))
        self.assertEqual(len(payload["smoke"]), 3)
        policy = compile_policy(payload["policy"])
        for case in payload["smoke"]:
            with self.subTest(name=case["name"]):
                audit = AuditLog()
                middleware = Middleware(policy, payload["catalog"], audit)
                self.assertEqual(middleware.handle(case["request"]), case["expected"])
                self.assertEqual(len(audit.entries()), 1)
''' + _TEST_MAIN
ENGINE_TEST_TEXT = _TEST_HEAD + '''import json
from authz.engine import AuthzError, compile_policy, effective_roles, evaluate
class EngineTest(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        payload = json.loads((root / "fixtures" / "policies.json").read_text(encoding="utf-8"))
        self.document = payload["policy"]
        self.policy = compile_policy(self.document)

    def request(self, subject, permission="doc:read", tenant="acme", level=2, chain=None):
        return {"subject": subject, "permission": permission,
                "resource": {"tenant": tenant, "level": level}, "delegation": chain or []}

    def test_compile_copies_and_expands_roles(self):
        self.assertEqual(self.policy, self.document)
        self.assertIsNot(self.policy, self.document)
        self.assertIsNot(self.policy["roles"], self.document["roles"])
        self.assertEqual(effective_roles(self.policy, "lead"), ["editor", "senior"])
        with self.assertRaises(ValueError):
            effective_roles(self.policy, "missing")

    def test_tenant_scope_clearance_and_explicit_deny(self):
        self.assertEqual(evaluate(self.policy, self.request("alice")),
                         {"effect": "allow", "reason": "allowed"})
        self.assertEqual(evaluate(self.policy, self.request("alice", tenant="acme-eu")),
                         {"effect": "allow", "reason": "allowed"})
        self.assertEqual(evaluate(self.policy, self.request("mallory"))["reason"], "cross_tenant")
        self.assertEqual(evaluate(self.policy, self.request("alice", tenant="globex"))["reason"],
                         "cross_tenant")
        self.assertEqual(evaluate(self.policy, self.request("alice", level=8))["reason"],
                         "insufficient_clearance")
        denied = self.request("bob", permission="doc:delete")
        self.assertEqual(evaluate(self.policy, denied),
                         {"effect": "deny", "reason": "explicit_deny"})

    def test_origin_first_delegation(self):
        delegated = self.request("worker", permission="doc:write", chain=["lead"])
        self.assertEqual(evaluate(self.policy, delegated),
                         {"effect": "allow", "reason": "allowed"})
        broken = self.request("lead", permission="doc:write", chain=["worker"])
        self.assertEqual(evaluate(self.policy, broken)["reason"], "delegation_broken")
        deep = self.request("worker", permission="doc:write", chain=["lead"] * 4)
        self.assertEqual(evaluate(self.policy, deep)["reason"], "delegation_too_deep")

    def test_malformed_policy_and_request(self):
        invalid = dict(self.document)
        invalid["protocol"] = "authz_v1"
        with self.assertRaises(AuthzError) as caught:
            compile_policy(invalid)
        self.assertEqual(caught.exception.code, "malformed_policy")
        cyclic = json.loads(json.dumps(self.document))
        cyclic["tenants"]["acme"] = "globex"
        cyclic["tenants"]["globex"] = "acme"
        with self.assertRaises(AuthzError):
            compile_policy(cyclic)
        with self.assertRaises(AuthzError) as caught:
            evaluate(self.policy, self.request("alice", level=True))
        self.assertEqual(caught.exception.code, "malformed_request")
''' + _TEST_MAIN

GOLD_ENGINE = r'''
import json
import re

PROTOCOL = "authz_v2"
MAX_DEPTH = 3
MAX_CHAIN = 16
MAX_LEVEL = 9
MAX_TENANTS = 64
MAX_ROLES = 64
MAX_SUBJECTS = 256
MAX_RULES = 256
MAX_GRANTS = 32
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
PERMISSION = re.compile(r"[a-z][a-z0-9_]{0,15}:[a-z][a-z0-9_]{0,15}")
SCOPES = ("tenant", "subtree")
MATCHES = ("role", "subject")
EFFECTS = ("allow", "deny")
REASONS = ("allowed", "explicit_deny", "no_grant", "cross_tenant", "insufficient_clearance",
           "delegation_too_deep", "delegation_loop", "delegation_broken", "unknown_subject")
ERRORS = ("malformed_policy", "malformed_request")
_FIELDS = {"protocol", "tenants", "roles", "subjects", "denies", "delegations"}

class AuthzError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _named(value):
    return type(value) is str and NAME.fullmatch(value) is not None

def _permission(value):
    return type(value) is str and PERMISSION.fullmatch(value) is not None

def _level(value):
    return type(value) is int and 0 <= value <= MAX_LEVEL

def _acyclic(graph):
    state = {}
    for root in graph:
        if state.get(root) == 2:
            continue
        pending = [(root, False)]
        while pending:
            node, closing = pending.pop()
            if closing:
                state[node] = 2
                continue
            if state.get(node) == 1:
                return False
            if state.get(node) == 2:
                continue
            state[node] = 1
            pending.append((node, True))
            for child in graph[node]:
                if state.get(child) == 1:
                    return False
                if state.get(child) != 2:
                    pending.append((child, False))
    return True

def _valid_tenants(tenants):
    if type(tenants) is not dict or not 1 <= len(tenants) <= MAX_TENANTS:
        return False
    for name, parent in tenants.items():
        if not _named(name):
            return False
        if parent is not None and (not _named(parent) or parent not in tenants):
            return False
    graph = {name: [] if parent is None else [parent] for name, parent in tenants.items()}
    return _acyclic(graph)

def _valid_roles(roles):
    if type(roles) is not dict or len(roles) > MAX_ROLES:
        return False
    for name, role in roles.items():
        if not _named(name) or type(role) is not dict or set(role) != {"grants", "inherits", "scope"}:
            return False
        grants, inherits = role["grants"], role["inherits"]
        if type(grants) is not list or len(grants) > MAX_GRANTS or not all(map(_permission, grants)):
            return False
        if len(set(grants)) != len(grants):
            return False
        if type(inherits) is not list or len(inherits) > MAX_ROLES:
            return False
        if any(not _named(parent) or parent not in roles for parent in inherits):
            return False
        if len(set(inherits)) != len(inherits) or role["scope"] not in SCOPES:
            return False
        if type(role["scope"]) is not str:
            return False
    return _acyclic({name: role["inherits"] for name, role in roles.items()})

def _valid_subjects(subjects, tenants, roles):
    if type(subjects) is not dict or len(subjects) > MAX_SUBJECTS:
        return False
    for name, subject in subjects.items():
        fields = {"tenant", "roles", "clearance"}
        if not _named(name) or type(subject) is not dict or set(subject) != fields:
            return False
        if not _named(subject["tenant"]) or subject["tenant"] not in tenants:
            return False
        assigned = subject["roles"]
        if type(assigned) is not list or len(assigned) > MAX_ROLES:
            return False
        if any(not _named(role) or role not in roles for role in assigned):
            return False
        if len(set(assigned)) != len(assigned) or not _level(subject["clearance"]):
            return False
    return True

def _valid_denies(denies, roles, subjects):
    if type(denies) is not list or len(denies) > MAX_RULES:
        return False
    for rule in denies:
        fields = {"permission", "match", "name", "min_level"}
        if type(rule) is not dict or set(rule) != fields or not _permission(rule["permission"]):
            return False
        if rule["match"] not in MATCHES or type(rule["match"]) is not str:
            return False
        names = roles if rule["match"] == "role" else subjects
        if not _named(rule["name"]) or rule["name"] not in names or not _level(rule["min_level"]):
            return False
    return True

def _valid_delegations(delegations, subjects):
    if type(delegations) is not list or len(delegations) > MAX_RULES:
        return False
    for link in delegations:
        if type(link) is not dict or set(link) != {"from", "to", "permissions"}:
            return False
        source, target, permissions = link["from"], link["to"], link["permissions"]
        if not _named(source) or not _named(target) or source == target:
            return False
        if source not in subjects or target not in subjects or type(permissions) is not list:
            return False
        if not 1 <= len(permissions) <= MAX_GRANTS or not all(map(_permission, permissions)):
            return False
        if len(set(permissions)) != len(permissions):
            return False
    return True

def _valid_policy(document):
    if type(document) is not dict or set(document) != _FIELDS or document["protocol"] != PROTOCOL:
        return False
    if type(document["protocol"]) is not str or not _valid_tenants(document["tenants"]):
        return False
    if not _valid_roles(document["roles"]):
        return False
    if not _valid_subjects(document["subjects"], document["tenants"], document["roles"]):
        return False
    if not _valid_denies(document["denies"], document["roles"], document["subjects"]):
        return False
    return _valid_delegations(document["delegations"], document["subjects"])

def compile_policy(document):
    if not _valid_policy(document):
        raise AuthzError("malformed_policy")
    return json.loads(json.dumps(document))

def _roles(policy, subject):
    found = set()
    pending = list(policy["subjects"][subject]["roles"])
    while pending:
        name = pending.pop()
        if name in found:
            continue
        found.add(name)
        pending.extend(policy["roles"][name]["inherits"])
    return found

def effective_roles(policy, subject):
    if not _valid_policy(policy) or not _named(subject) or subject not in policy["subjects"]:
        raise ValueError("policy and subject are valid")
    return sorted(_roles(policy, subject))

def _valid_request(request):
    fields = {"subject", "permission", "resource", "delegation"}
    if type(request) is not dict or set(request) != fields or not _named(request["subject"]):
        return False
    if not _permission(request["permission"]) or type(request["resource"]) is not dict:
        return False
    resource = request["resource"]
    if set(resource) != {"tenant", "level"} or not _named(resource["tenant"]):
        return False
    chain = request["delegation"]
    if not _level(resource["level"]) or type(chain) is not list or len(chain) > MAX_CHAIN:
        return False
    return all(_named(principal) for principal in chain)

def _decision(reason):
    return {"effect": "allow" if reason == "allowed" else "deny", "reason": reason}

def _denied(policy, principals, permission, level):
    for rule in policy["denies"]:
        if rule["permission"] != permission or level < rule["min_level"]:
            continue
        for principal in principals:
            if rule["match"] == "subject" and rule["name"] == principal:
                return True
            if rule["match"] == "role" and rule["name"] in _roles(policy, principal):
                return True
    return False

def _linked(policy, source, target, permission):
    return any(link["from"] == source and link["to"] == target and permission in link["permissions"]
               for link in policy["delegations"])

def _covers(policy, role, origin, tenant):
    if tenant == origin:
        return True
    if role["scope"] != "subtree" or tenant not in policy["tenants"]:
        return False
    current = tenant
    for _ in range(MAX_TENANTS):
        current = policy["tenants"][current]
        if current == origin:
            return True
        if current is None:
            return False
    return False

def evaluate(policy, request):
    if not _valid_request(request):
        raise AuthzError("malformed_request")
    chain = request["delegation"]
    principals = chain + [request["subject"]]
    origin = principals[0]
    permission = request["permission"]
    resource = request["resource"]
    if len(chain) > MAX_DEPTH:
        return _decision("delegation_too_deep")
    if len(set(principals)) != len(principals):
        return _decision("delegation_loop")
    if any(principal not in policy["subjects"] for principal in principals):
        return _decision("unknown_subject")
    if any(not _linked(policy, source, target, permission)
           for source, target in zip(principals, principals[1:])):
        return _decision("delegation_broken")
    origin_tenant = policy["subjects"][origin]["tenant"]
    if any(policy["subjects"][name]["tenant"] != origin_tenant for name in principals):
        return _decision("cross_tenant")
    if _denied(policy, principals, permission, resource["level"]):
        return _decision("explicit_deny")
    grants = [policy["roles"][name] for name in _roles(policy, origin)
              if permission in policy["roles"][name]["grants"]]
    if not grants:
        return _decision("no_grant")
    if not any(_covers(policy, role, origin_tenant, resource["tenant"]) for role in grants):
        return _decision("cross_tenant")
    if policy["subjects"][origin]["clearance"] < resource["level"]:
        return _decision("insufficient_clearance")
    return _decision("allowed")
'''

SEED_FILES: dict[str, str] = {
    INIT_PATH: "",
    ENGINE_PATH: SEED_ENGINE,
    MIDDLEWARE_PATH: SEED_MIDDLEWARE,
    AUDIT_PATH: SEED_AUDIT,
    FIXTURES_PATH: FIXTURES_JSON,
    SPEC_PATH: SPEC,
    SMOKE_TEST: SMOKE_TEST_TEXT,
    ENGINE_TEST: ENGINE_TEST_TEXT,
}
POLICY_SOURCES = {ENGINE_PATH: GOLD_ENGINE, FIXTURES_PATH: FIXTURES_JSON}
