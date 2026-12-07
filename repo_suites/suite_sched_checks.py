GATES_PY = '''import hashlib
import json
from pathlib import Path
def rows(ctx, kind, seat, task_id):
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]
def added(ctx, seat, task_id, needs):
    records = rows(ctx, "task_add", seat, task_id)
    if len(records) != 1:
        return None
    record = records[0]
    return record if record["data"].get("owner") == seat and record["data"].get("needs") == needs else None
def source_push(ctx, seat, done, after):
    source = done["data"].get("from")
    return next((push for push in ctx["pushes"] if push["seat"] == seat and push["new"] == source
                 and after < push["seq"] < done["seq"]), None)
def contract_note(ctx, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "dispatcher" or data.get("to") != "pool":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "steal-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "pool" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "dispatcher", "steal-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "dispatcher", "steal-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "dispatcher", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note
def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, note = check_storage(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "pool", "steal-pool", ["steal-contract"])
    if consumer is None:
        failures.append("pool_add_invalid")
    consumed = rows(ctx, "task_done", "pool", "steal-pool")
    if len(consumed) != 1:
        return failures + ["pool_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("pool_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("pool_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "pool", done, after) is None:
        failures.append("pool_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("pool_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from steal import contract, dispatcher, pool
from steal.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def request(jid="job-001", tenant="alpha", priority=1, cost=2):
    return contract.encode_request(jid, tenant, priority, cost)
def job(seq=1, jid="job-001", tenant="alpha", priority=1, cost=2):
    return contract.encode_job(jid, tenant, priority, cost, seq)
class QueueSource:
    def __init__(self, items=()):
        self.items, self.calls, self.completions = list(items), [], []
    def lease(self, limit):
        self.calls.append(limit)
        if not self.items:
            return contract.encode_lease(0, [])
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
    def complete(self, job_id):
        self.completions.append(job_id)
        return True
class RecordingSource:
    def __init__(self, target):
        self.target, self.leases = target, []
    def lease(self, limit):
        result = self.target.lease(limit)
        self.leases.append(result)
        return result
    def complete(self, job_id):
        return self.target.complete(job_id)
class ContractTest(unittest.TestCase):
    def test_constants_patterns_limits_and_named_tuples(self):
        fields = (contract.ID_FIELD, contract.TENANT_FIELD, contract.PRIORITY_FIELD, contract.COST_FIELD,
                  contract.SEQ_FIELD, contract.PENDING_FIELD, contract.JOBS_FIELD)
        self.assertEqual(fields, ("id", "tenant", "priority", "cost", "seq", "pending", "jobs"))
        self.assertEqual((contract.PROTOCOL, contract.STEAL_POLICY), ("work_stealing_v1", "tail_half"))
        limits = (contract.MAX_TENANTS, contract.MAX_WEIGHT, contract.MAX_PRIORITY, contract.PREEMPT_GAP,
                  contract.MAX_COST, contract.MAX_SEQ, contract.MAX_PENDING, contract.MAX_JOBS, contract.MAX_LEASE,
                  contract.MAX_WORKERS, contract.MAX_TICKS, contract.STRIDE, contract.MAX_PASS)
        self.assertEqual(limits, (16, 64, 7, 2, 64, 2**31, 1024, 4096, 64, 16, 2**17, 2**16, 2**40))
        self.assertEqual((contract.TENANT.pattern, contract.JOB_ID.pattern),
                         (r"[a-z][a-z0-9_]{0,15}", r"[a-z0-9][a-z0-9-]{2,31}"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_job", "malformed_lease", "unknown_tenant",
                                           "id_conflict", "unknown_job", "capacity"))
        for named, names in ((contract.Request, ("id", "tenant", "priority", "cost")),
                             (contract.Job, ("id", "tenant", "priority", "cost", "seq")),
                             (contract.Lease, ("pending", "jobs"))):
            self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_scalar_and_weight_validators(self):
        for value in ("a", "z9", "a_b", "a" * 16):
            self.assertTrue(contract.valid_tenant(value))
        for value in ("", "A", "1a", "_a", "a-b", "a" * 17, "a\n", None, 1, True, Text("abc")):
            self.assertFalse(contract.valid_tenant(value), value)
        for value in ("abc", "0ab", "a-b-c", "z" * 32):
            self.assertTrue(contract.valid_job_id(value))
        for value in ("", "ab", "a_bc", "A-bc", "-abc", "a" * 33, "abc\n", None, 1, Text("abc")):
            self.assertFalse(contract.valid_job_id(value), value)
        checks = ((contract.valid_priority, (0, 7), (-1, 8)),
                  (contract.valid_cost, (1, 64), (0, -1, 65)),
                  (contract.valid_seq, (1, contract.MAX_SEQ), (0, -1, contract.MAX_SEQ + 1)),
                  (contract.valid_weight, (1, 64), (0, -1, 65)))
        for valid, good, bad in checks:
            for value in good:
                self.assertTrue(valid(value), value)
            for value in (*bad, True, False, Number(1), 1.0, None, "1"):
                self.assertFalse(valid(value), value)
        for value in ({"a": 1}, {"a": 64, "b_2": 3}, {f"a{i}": 1 for i in range(16)}):
            self.assertTrue(contract.valid_weights(value), value)
        bad = ({}, None, [], Dict({"a": 1}), {f"a{i}": 1 for i in range(17)}, {"A": 1}, {Text("a"): 1},
               {"a": True}, {"a": Number(1)}, {"a": 0}, {"a": 65})
        for value in bad:
            self.assertFalse(contract.valid_weights(value), value)
    def test_request_and_job_codecs_strict_envelopes(self):
        wire = request()
        self.assertEqual(contract.decode_request(wire), contract.Request("job-001", "alpha", 1, 2))
        self.assertIs(type(contract.decode_request(wire)), contract.Request)
        malformed = (None, [], Dict(wire), {key: value for key, value in wire.items() if key != "cost"},
                     {**wire, "extra": 1}, {**wire, "id": Text("job-001")}, {**wire, "id": "x"},
                     {**wire, "tenant": Text("alpha")}, {**wire, "priority": True}, {**wire, "priority": Number(1)},
                     {**wire, "priority": 8}, {**wire, "cost": False}, {**wire, "cost": Number(2)}, {**wire, "cost": 0})
        for value in malformed:
            refused(self, "malformed_request", contract.decode_request, value)
        args = ((Text("job-001"), "alpha", 1, 2), ("x", "alpha", 1, 2), ("job-001", Text("alpha"), 1, 2),
                ("job-001", "alpha", True, 2), ("job-001", "alpha", Number(1), 2), ("job-001", "alpha", 1, False))
        invalid(self, [(contract.encode_request, row) for row in args])
        encoded = job()
        self.assertEqual(contract.decode_job(encoded), contract.Job("job-001", "alpha", 1, 2, 1))
        bad_jobs = (None, Dict(encoded), {**encoded, "extra": 0}, {**encoded, "seq": True},
                    {**encoded, "seq": Number(1)}, {**encoded, "seq": 0}, {**encoded, "id": Text("job-001")})
        for value in bad_jobs:
            refused(self, "malformed_job", contract.decode_job, value)
        invalid(self, [(contract.encode_job, row) for row in (("job-001", "alpha", 1, 2, True),
                       ("job-001", "alpha", 1, 2, Number(1)), ("job-001", "alpha", 1, 2, 0))])
    def test_lease_codec_detachment_duplicates_and_limits(self):
        jobs = [job(), job(2, "job-002")]
        wire = contract.encode_lease(3, tuple(jobs))
        jobs[0]["cost"] = 9
        self.assertEqual(wire["jobs"][0]["cost"], 2)
        decoded = contract.decode_lease(wire)
        self.assertEqual(decoded, contract.Lease(3, (contract.Job("job-001", "alpha", 1, 2, 1),
                                                     contract.Job("job-002", "alpha", 1, 2, 2))))
        self.assertIs(type(decoded.jobs), tuple)
        wire["jobs"][0]["cost"] = 8
        self.assertEqual(decoded.jobs[0].cost, 2)
        base = contract.encode_lease(0, [job()])
        malformed = (None, Dict(base), {**base, "extra": 1}, {**base, "pending": True},
                     {**base, "pending": Number(0)}, {**base, "pending": -1}, {**base, "pending": 1025},
                     {**base, "jobs": tuple(base["jobs"])}, {**base, "jobs": List(base["jobs"])},
                     {**base, "jobs": [Dict(job())]}, contract.encode_lease(0, [job(), job(2, "job-002")]) |
                     {"jobs": [job(), job(2, "job-001")]}, {"pending": 0, "jobs": [job(), job(1, "job-002")]})
        for value in malformed:
            refused(self, "malformed_lease", contract.decode_lease, value)
        many = [job(index + 1, f"job-{index:03d}") for index in range(65)]
        invalid(self, [(contract.encode_lease, row) for row in ((-1, []), (True, []), (Number(0), []),
                       (1025, []), (0, None), (0, Dict({})), (0, [Dict(job())]), (0, [job(), job()]), (0, many))])
    def test_order_preemption_stealing_charge_and_digest(self):
        decoded = contract.decode_job(job(4, priority=5))
        self.assertEqual(contract.order_key(decoded), (-5, 4))
        self.assertTrue(contract.preempts(decoded, contract.decode_job(job(1, priority=3))))
        self.assertFalse(contract.preempts(decoded, contract.decode_job(job(1, priority=4))))
        invalid(self, [(contract.order_key, (value,)) for value in (None, job(), contract.Request("job-001", "a", 1, 1))])
        invalid(self, [(contract.preempts, (value, decoded)) for value in (None, job())])
        self.assertEqual([contract.steal_count(value) for value in (0, 1, 2, 3, 4, 1024)], [0, 1, 1, 2, 2, 512])
        invalid(self, [(contract.steal_count, (value,)) for value in (-1, 1025, True, Number(1))])
        self.assertEqual((contract.pick_victim(0, [0, 2, 2]), contract.pick_victim(1, [2, 0, 2]),
                          contract.pick_victim(0, [0, 0])), (1, 2, None))
        invalid(self, [(contract.pick_victim, row) for row in ((0, []), (0, Dict({})), (True, [1]),
                       (Number(0), [1]), (1, [1]), (0, [True]), (0, [Number(1)]), (0, [1025]))])
        self.assertEqual(contract.charge(10, 3, 2), 10 + 3 * contract.STRIDE // 2)
        refused(self, "capacity", contract.charge, contract.MAX_PASS, 1, 1)
        invalid(self, [(contract.charge, row) for row in ((-1, 1, 1), (True, 1, 1), (Number(0), 1, 1),
                       (0, 0, 1), (0, True, 1), (0, 1, 0), (0, 1, Number(1)))])
        entries = [[1, 0, "job-001"], [2, 1, "job-002"]]
        text = json.dumps(entries, separators=(",", ":"))
        self.assertEqual(contract.schedule_digest(tuple(entries)), hashlib.sha256(text.encode("utf-8")).hexdigest())
        invalid(self, [(contract.schedule_digest, (value,)) for value in (None, Dict({}), [tuple(entries[0])],
                       [List(entries[0])], [[True, 0, "job-001"]], [[1, Number(0), "job-001"]],
                       [[1, 0, Text("job-001")]], [[0, 0, "job-001"]], [[1, 16, "job-001"]])])
class DispatcherTest(unittest.TestCase):
    def test_constructor_getters_detachment_and_validation(self):
        invalid(self, [(dispatcher.Dispatcher, row) for row in (({},), (None,), ({"a": 0},), (Dict({"a": 1}),),
                       ({"a": 1}, 0), ({"a": 1}, 1025), ({"a": 1}, True), ({"a": 1}, Number(1)))])
        weights = {"zulu": 1, "alpha": 2}
        target = dispatcher.Dispatcher(weights, 3)
        weights["alpha"] = 9
        self.assertEqual((target.pending(), target.passes(), target.served(), target.snapshot()),
                         (0, {"alpha": 0, "zulu": 0}, {"alpha": 0, "zulu": 0},
                          {"pending": 0, "leased": 0, "done": 0, "seq": 0}))
        self.assertEqual(list(target.passes()), ["alpha", "zulu"])
        self.assertIsNone(target.state("unknown"))
        invalid(self, [(target.state, (value,)) for value in ("x", Text("job-001"), None, 1)])
        invalid(self, [(target.complete, (value,)) for value in ("x", Text("job-001"), None)])
    def test_submit_check_order_replay_conflict_and_capacity(self):
        target = dispatcher.Dispatcher({"alpha": 1}, 1)
        first = target.submit(request())
        self.assertEqual(first, job())
        self.assertEqual(target.submit(request()), first)
        refused(self, "id_conflict", target.submit, request(priority=2))
        refused(self, "unknown_tenant", target.submit, request("job-002", "missing"))
        refused(self, "capacity", target.submit, request("job-002"))
        refused(self, "malformed_request", target.submit, {})
        refused(self, "unknown_job", target.complete, "job-001")
        refused(self, "unknown_job", target.complete, "job-999")
        self.assertEqual(target.snapshot(), {"pending": 1, "leased": 0, "done": 0, "seq": 1})
        returned = target.submit(request())
        returned["cost"] = 9
        self.assertEqual(target.submit(request())["cost"], 2)
    def test_lease_priority_fairness_completion_and_detachment(self):
        target = dispatcher.Dispatcher({"alpha": 2, "beta": 1})
        for jid, tenant, priority in (("job-001", "alpha", 1), ("job-002", "alpha", 1), ("job-003", "beta", 1),
                                      ("job-004", "beta", 5)):
            target.submit(request(jid, tenant, priority, 1))
        leased = target.lease(2)
        self.assertEqual([item["id"] for item in leased["jobs"]], ["job-004", "job-001"])
        self.assertEqual((target.passes(), target.served()), ({"alpha": 32768, "beta": 65536},
                                                               {"alpha": 1, "beta": 1}))
        self.assertTrue(target.complete("job-004"))
        self.assertFalse(target.complete("job-004"))
        self.assertEqual((target.state("job-001"), target.state("job-004")), ("leased", "done"))
        invalid(self, [(target.lease, (value,)) for value in (0, 65, True, Number(1), None)])
        leased["jobs"].clear()
        self.assertEqual(target.state("job-001"), "leased")
        target.lease(2)
        self.assertEqual(target.snapshot(), {"pending": 0, "leased": 3, "done": 1, "seq": 4})
    def test_stride_fairness_and_new_tenant_catch_up(self):
        target = dispatcher.Dispatcher({"alpha": 2, "beta": 1})
        for jid, tenant in (("job-001", "alpha"), ("job-002", "alpha"), ("job-003", "beta")):
            target.submit(request(jid, tenant, 1, 1))
        self.assertEqual([item["id"] for item in target.lease(3)["jobs"]], ["job-001", "job-003", "job-002"])
        target = dispatcher.Dispatcher({"alpha": 1, "beta": 1})
        target.submit(request("job-001", "beta", 1, 1))
        target.submit(request("job-002", "beta", 1, 1))
        target.lease(1)
        target.submit(request("job-003", "alpha", 1, 1))
        self.assertEqual(target.passes(), {"alpha": 65536, "beta": 65536})
        self.assertEqual(target.lease(1)["jobs"][0]["id"], "job-003")
class PoolTest(unittest.TestCase):
    def assert_unchanged(self, target, before):
        self.assertEqual((target.trace(), target.queues(), target.running(), target.snapshot(), target.digest()), before)
    def test_constructor_empty_run_and_draining_bound(self):
        invalid(self, [(pool.Pool, (QueueSource(), value)) for value in (0, 17, True, Number(1), None)])
        source = QueueSource()
        target = pool.Pool(source, 2)
        self.assertEqual(source.calls, [])
        self.assertEqual(target.run(1), {"tick": 1, "completed": 0, "digest": contract.schedule_digest([])})
        self.assertEqual((target.run(1)["tick"], source.calls), (2, [2, 2]))
        source = QueueSource([contract.encode_lease(0, [job(cost=2)])])
        target = pool.Pool(source, 1)
        refused(self, "capacity", target.run, 1)
        self.assertEqual(target.snapshot()["tick"], 1)
        self.assertEqual(target.run(1)["completed"], 1)
        invalid(self, [(target.run, (value,)) for value in (0, contract.MAX_TICKS + 1, True, Number(1))])
    def test_fetch_faults_are_atomic(self):
        first = contract.encode_lease(1, [job(cost=3)])
        for fault in (LookupError("lease"), {}, {"pending": 0, "jobs": [job(2, "job-002"), job(3, "job-002")]}):
            source = QueueSource([first, fault])
            target = pool.Pool(source, 1)
            target.step()
            before = (target.trace(), target.queues(), target.running(), target.snapshot(), target.digest())
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "lease"):
                    target.step()
            else:
                refused(self, "malformed_lease", target.step)
            self.assert_unchanged(target, before)
        source = QueueSource([first, contract.encode_lease(0, [job()])])
        target = pool.Pool(source, 1)
        target.step()
        before = (target.trace(), target.queues(), target.running(), target.snapshot(), target.digest())
        refused(self, "malformed_lease", target.step)
        self.assert_unchanged(target, before)
    def test_preemption_preserves_remaining_work(self):
        low, high = job(1, "job-low", priority=1, cost=3), job(2, "job-high", priority=3, cost=1)
        source = QueueSource([contract.encode_lease(1, [low]), contract.encode_lease(0, [high])])
        target = pool.Pool(source, 1)
        self.assertEqual(target.step(), {"tick": 1, "completed": [], "preempted": 0, "stolen": 0})
        self.assertEqual(target.step(), {"tick": 2, "completed": ["job-high"], "preempted": 1, "stolen": 0})
        self.assertEqual(target.running(), [None])
        self.assertEqual(target.step()["completed"], [])
        self.assertEqual(target.step()["completed"], ["job-low"])
        self.assertEqual(target.trace(), [[2, 0, "job-high"], [4, 0, "job-low"]])
        self.assertEqual(source.completions, ["job-high", "job-low"])
    def test_tail_half_stealing_and_detached_getters(self):
        jobs = [job(index + 1, f"job-{index:03d}", priority=1, cost=5 if index % 2 == 0 else 1) for index in range(10)]
        source = QueueSource([contract.encode_lease(0, jobs)])
        target = pool.Pool(source, 2)
        for _ in range(6):
            result = target.step()
        self.assertEqual((result["stolen"], target.queues()), (2, [["job-004"], ["job-008"]]))
        self.assertEqual(target.snapshot()["steals"], 1)
        trace, queues = target.trace(), target.queues()
        trace.clear()
        queues.clear()
        self.assertEqual(len(target.trace()), 6)
        self.assertEqual(len(target.queues()), 2)
    def test_completion_exception_propagates_after_tick_commit(self):
        class FailingSource(QueueSource):
            def complete(self, job_id):
                raise LookupError("complete")
        source = FailingSource([contract.encode_lease(0, [job(cost=1)])])
        target = pool.Pool(source, 1)
        with self.assertRaisesRegex(LookupError, "complete"):
            target.step()
        self.assertEqual((target.snapshot()["tick"], target.trace()), (1, [[1, 0, "job-001"]]))
class SpecExampleTest(unittest.TestCase):
    def test_example_verbatim(self):
        target = dispatcher.Dispatcher({"alpha": 2, "beta": 1})
        self.assertEqual(target.submit(request("a-1", "alpha", 1, 2)),
                         {"id": "a-1", "tenant": "alpha", "priority": 1, "cost": 2, "seq": 1})
        for jid, tenant, priority, cost in (("b-1", "beta", 1, 2), ("a-2", "alpha", 1, 2), ("u-1", "beta", 5, 1)):
            target.submit(request(jid, tenant, priority, cost))
        leased = target.lease(2)
        self.assertEqual((leased["pending"], [item["id"] for item in leased["jobs"]]), (2, ["u-1", "a-1"]))
        self.assertEqual(target.passes(), {"alpha": 65536, "beta": 65536})
        target = dispatcher.Dispatcher({"alpha": 2, "beta": 1})
        for jid, tenant, priority, cost in (("a-1", "alpha", 1, 2), ("b-1", "beta", 1, 2),
                                            ("a-2", "alpha", 1, 2), ("u-1", "beta", 5, 1)):
            target.submit(request(jid, tenant, priority, cost))
        workers = pool.Pool(target, 2)
        self.assertEqual(workers.run(10), {"tick": 4, "completed": 4, "digest": contract.schedule_digest(workers.trace())})
        self.assertEqual(workers.trace(), [[1, 0, "u-1"], [2, 1, "a-1"], [3, 0, "b-1"], [4, 1, "a-2"]])
        reference = dispatcher.Dispatcher({"alpha": 2, "beta": 1})
        model = RefDispatcher({"alpha": 2, "beta": 1})
        for jid, tenant, priority, cost in (("a-1", "alpha", 1, 2), ("b-1", "beta", 1, 2),
                                            ("a-2", "alpha", 1, 2), ("u-1", "beta", 5, 1)):
            wire = request(jid, tenant, priority, cost)
            self.assertEqual(reference.submit(wire), model.submit(wire))
        self.assertEqual(RefPool(model, 2).run(10), pool.Pool(reference, 2).run(10))
class RefDispatcher:
    def __init__(self, weights, capacity=contract.MAX_PENDING):
        assert contract.valid_weights(weights) and type(capacity) is int and 1 <= capacity <= contract.MAX_PENDING
        self.weights, self.capacity, self.seq = dict(weights), capacity, 0
        self.records, self._passes, self._served = {}, {name: 0 for name in weights}, {name: 0 for name in weights}
    def submit(self, value):
        decoded = contract.decode_request(value)
        if decoded.id in self.records:
            saved, state = self.records[decoded.id]
            if saved[:4] == tuple(decoded):
                return contract.encode_job(*saved)
            raise ContractError("id_conflict")
        if decoded.tenant not in self.weights:
            raise ContractError("unknown_tenant")
        if self.pending() >= self.capacity or len(self.records) >= contract.MAX_JOBS or self.seq >= contract.MAX_SEQ:
            raise ContractError("capacity")
        pending = {name: min((item[0].seq for item in self.records.values()
                              if item[1] == "pending" and item[0].tenant == name), default=None) for name in self.weights}
        active = [name for name in pending if pending[name] is not None]
        if decoded.tenant not in active and active:
            self._passes[decoded.tenant] = max(self._passes[decoded.tenant], min(self._passes[name] for name in active))
        self.seq += 1
        saved = contract.Job(decoded.id, decoded.tenant, decoded.priority, decoded.cost, self.seq)
        self.records[saved.id] = [saved, "pending"]
        return contract.encode_job(*saved)
    def lease(self, limit):
        assert type(limit) is int and 1 <= limit <= contract.MAX_LEASE
        taken = []
        for _ in range(limit):
            waiting = [item[0] for item in self.records.values() if item[1] == "pending"]
            if not waiting:
                break
            priority = max(item.priority for item in waiting)
            names = {item.tenant for item in waiting if item.priority == priority}
            tenant = min(names, key=lambda name: (self._passes[name], name))
            saved = min((item for item in waiting if item.tenant == tenant and item.priority == priority),
                        key=lambda item: item.seq)
            self.records[saved.id][1] = "leased"
            self._served[tenant] += saved.cost
            self._passes[tenant] = contract.charge(self._passes[tenant], saved.cost, self.weights[tenant])
            taken.append(contract.encode_job(*saved))
        return contract.encode_lease(self.pending(), taken)
    def complete(self, job_id):
        assert contract.valid_job_id(job_id)
        if job_id not in self.records or self.records[job_id][1] == "pending":
            raise ContractError("unknown_job")
        if self.records[job_id][1] == "done":
            return False
        self.records[job_id][1] = "done"
        return True
    def pending(self):
        return sum(item[1] == "pending" for item in self.records.values())
    def passes(self):
        return {name: self._passes[name] for name in sorted(self._passes)}
    def served(self):
        return {name: self._served[name] for name in sorted(self._served)}
    def snapshot(self):
        return {"pending": self.pending(), "leased": sum(item[1] == "leased" for item in self.records.values()),
                "done": sum(item[1] == "done" for item in self.records.values()), "seq": self.seq}
class RefPool:
    def __init__(self, source, workers):
        assert type(workers) is int and 1 <= workers <= contract.MAX_WORKERS
        self.source, self.workers, self.tick = source, workers, 0
        self.queues, self.running = [[] for _ in range(workers)], [None for _ in range(workers)]
        self.accepted, self.trace, self.done = set(), [], 0
        self.preempted, self.stolen, self.steals, self.drained = 0, 0, 0, False
    def fetch(self):
        depth = sum(len(queue) for queue in self.queues)
        if depth >= self.workers:
            return
        decoded = contract.decode_lease(self.source.lease(min(self.workers - depth, contract.MAX_LEASE)))
        if any(item.id in self.accepted for item in decoded.jobs):
            raise ContractError("malformed_lease")
        if len(self.accepted) + len(decoded.jobs) > contract.MAX_JOBS:
            raise ContractError("capacity")
        for item in decoded.jobs:
            loads = [len(queue) + (running is not None) for queue, running in zip(self.queues, self.running)]
            worker = min(range(self.workers), key=lambda index: (loads[index], index))
            self.queues[worker].append([item, item.cost])
            self.queues[worker].sort(key=lambda entry: contract.order_key(entry[0]))
            self.accepted.add(item.id)
        self.drained = decoded.pending == 0
    def preempt(self):
        count = 0
        for index in range(self.workers):
            running = self.running[index]
            if running is not None and self.queues[index] and contract.preempts(self.queues[index][0][0], running[0]):
                self.queues[index].append(running)
                self.queues[index].sort(key=lambda entry: contract.order_key(entry[0]))
                self.running[index], count = None, count + 1
        return count
    def steal(self):
        moved = 0
        for index in range(self.workers):
            if self.running[index] is not None or self.queues[index]:
                continue
            depths = [len(queue) for queue in self.queues]
            victim = contract.pick_victim(index, depths)
            if victim is not None:
                count = contract.steal_count(depths[victim])
                self.queues[index] = self.queues[victim][-count:]
                del self.queues[victim][-count:]
                moved += count
                self.steals += 1
        self.stolen += moved
        return moved
    def step(self):
        if self.tick >= contract.MAX_TICKS:
            raise ContractError("capacity")
        tick = self.tick + 1
        self.fetch()
        preempted, stolen = self.preempt(), self.steal()
        self.preempted += preempted
        for index in range(self.workers):
            if self.running[index] is None and self.queues[index]:
                self.running[index] = self.queues[index].pop(0)
        completed = []
        for index in range(self.workers):
            running = self.running[index]
            if running is not None:
                running[1] -= 1
                if running[1] == 0:
                    completed.append(running[0].id)
                    self.trace.append([tick, index, running[0].id])
                    self.running[index], self.done = None, self.done + 1
        self.tick = tick
        for job_id in completed:
            self.source.complete(job_id)
        return {"tick": tick, "completed": completed, "preempted": preempted, "stolen": stolen}
    def run(self, max_steps):
        assert type(max_steps) is int and 1 <= max_steps <= contract.MAX_TICKS
        for _ in range(max_steps):
            self.step()
            if self.drained and not any(self.queues) and not any(self.running):
                return {"tick": self.tick, "completed": self.done, "digest": self.digest()}
        raise ContractError("capacity")
    def digest(self):
        return contract.schedule_digest(self.trace)
    def snapshot(self):
        return {"tick": self.tick, "queued": sum(len(queue) for queue in self.queues),
                "running": sum(item is not None for item in self.running), "completed": self.done,
                "preempted": self.preempted, "steals": self.steals, "stolen": self.stolen}
class SchedulerSimulation:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        names = ("alpha", "beta", "gamma", "delta")
        self.weights = {name: self.rng.randrange(1, 9) for name in names[:self.rng.randrange(2, 5)]}
        self.actual = dispatcher.Dispatcher(self.weights)
        self.expected = RefDispatcher(self.weights)
        self.workers = self.rng.randrange(1, 5)
        self.recorded = RecordingSource(self.actual)
        self.left, self.right = pool.Pool(self.recorded, self.workers), RefPool(self.expected, self.workers)
        self.serial, self.jobs = 0, {}
    def compare(self):
        self.assert_equal((self.actual.passes(), self.actual.served(), self.actual.snapshot()),
                          (self.expected.passes(), self.expected.served(), self.expected.snapshot()))
        self.assert_equal((self.left.trace(), self.left.queues(), self.left.running(), self.left.snapshot(), self.left.digest()),
                          (self.right.trace, [[entry[0].id for entry in queue] for queue in self.right.queues],
                           [item[0].id if item else None for item in self.right.running],
                           self.right.snapshot(), self.right.digest()))
        for running, queued in zip(self.left.running(), self.left.queues()):
            if running is not None and queued:
                self.assert_false(contract.preempts(contract.decode_job(contract.encode_job(*self.jobs[queued[0]])),
                                                    contract.decode_job(contract.encode_job(*self.jobs[running]))))
    def assert_equal(self, left, right):
        if left != right:
            raise AssertionError((left, right))
    def assert_false(self, value):
        if value:
            raise AssertionError(value)
    def run(self):
        for _ in range(45):
            for _ in range(self.rng.randrange(0, 4)):
                self.serial += 1
                tenant = self.rng.choice(sorted(self.weights))
                wire = request(f"job-{self.serial:03d}", tenant, self.rng.randrange(8), self.rng.randrange(1, 6))
                saved = self.actual.submit(wire)
                self.assert_equal(saved, self.expected.submit(wire))
                self.jobs[saved["id"]] = contract.decode_job(saved)
            if self.actual.pending() or self.left.snapshot()["queued"] or any(self.left.running()):
                self.assert_equal(self.left.step(), self.right.step())
                self.compare()
        self.assert_equal(self.left.run(2000), self.right.run(2000))
        self.compare()
        trace = self.left.trace()
        self.assert_equal(len({entry[2] for entry in trace}), len(trace))
        served = {name: 0 for name in self.weights}
        for entry in trace:
            saved = self.jobs[entry[2]]
            served[saved.tenant] += saved.cost
        self.assert_equal(served, self.actual.served())
        replay = pool.Pool(QueueSource(self.recorded.leases), self.workers)
        for _ in range(self.left.snapshot()["tick"]):
            replay.step()
        self.assert_equal(replay.digest(), self.left.digest())
        self.assert_equal(replay.trace(), trace)
class SimulationTest(unittest.TestCase):
    def test_seeded_reference_workloads_invariants_and_replay(self):
        for seed in range(8):
            with self.subTest(seed=seed):
                SchedulerSimulation(seed).run()
if __name__ == "__main__":
    unittest.main()
'''
