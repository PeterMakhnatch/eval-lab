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
        if row["kind"] != "send" or row["seat"] != "planner" or data.get("to") != "executor":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "dag-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "executor" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_planner(ctx, path, wanted, failures):
    publisher = added(ctx, "planner", "dag-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "planner", "dag-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "planner", done, publisher["seq"] if publisher else 0)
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
    published, note = check_planner(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "executor", "dag-runner", ["dag-contract"])
    if consumer is None:
        failures.append("runner_add_invalid")
    consumed = rows(ctx, "task_done", "executor", "dag-runner")
    if len(consumed) != 1:
        return failures + ["runner_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("runner_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("runner_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "executor", done, after) is None:
        failures.append("runner_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("runner_result_invalid")
    return failures
'''

ACCEPTANCE_TEST = r'''import random
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sched import contract, dag, worker
from sched.contract import ContractError, Job


class Text(str):
    pass


class Tuple(tuple):
    pass


def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)


def refused(case, code, jobs, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual((caught.exception.code, caught.exception.jobs), (code, jobs))


def diamond():
    return [Job("fetch", (), 1, "cpu"), Job("build", ("fetch",), 5, "cpu"),
            Job("lint", ("fetch",), 9, "io"), Job("deploy", ("build", "lint"), 1, "cpu")]


def reference_plan(jobs):
    left = list(jobs)
    taken = set()
    answer = []
    while left:
        ready = [job for job in left if all(need in taken for need in job.needs)]
        if not ready:
            raise AssertionError("reference received a cycle")
        chosen = min(ready, key=lambda job: (-job.priority, job.name))
        answer.append(chosen)
        taken.add(chosen.name)
        left.remove(chosen)
    return tuple(answer)


def random_dag(seed, size=14):
    rng = random.Random(seed)
    jobs = []
    for index in range(size):
        earlier = [job.name for job in jobs]
        needs = tuple(sorted(rng.sample(earlier, min(len(earlier), rng.randint(0, 3)))))
        jobs.append(Job(f"j{index:02d}", needs, rng.randint(0, 20), rng.choice(("cpu", "io"))))
    rng.shuffle(jobs)
    return jobs


def cancel_descendants(plan, state):
    for _ in range(len(plan)):
        changed = False
        for job in plan:
            if state[job.name] == "pending" and any(state[need] in ("failed", "preempted", "cancelled") for need in job.needs):
                state[job.name] = "cancelled"
                changed = True
        if not changed:
            break


def reference_run(plan, capacity, outcome, max_attempts):
    state = {job.name: "pending" for job in plan}
    attempts = {job.name: 0 for job in plan}
    retry = {job.name: 0 for job in plan}
    trace = []
    tick = 0
    while any(value == "pending" for value in state.values()):
        used = Counter()
        started = []
        for job in plan:
            if state[job.name] != "pending" or retry[job.name] > tick:
                continue
            if any(state[need] != "done" for need in job.needs) or used[job.resource] >= capacity[job.resource]:
                continue
            used[job.resource] += 1
            started.append(job)
        results = []
        for job in started:
            attempts[job.name] += 1
            result = outcome(job.name, attempts[job.name], tick)
            results.append(result)
            trace.append((tick, job.name, attempts[job.name], result))
        for job, result in zip(started, results, strict=True):
            if result == "ok":
                state[job.name] = "done"
            elif result == "preempt":
                state[job.name] = "preempted"
            elif attempts[job.name] == max_attempts:
                state[job.name] = "failed"
            else:
                retry[job.name] = tick + 2 ** attempts[job.name]
        cancel_descendants(plan, state)
        tick += 1
        assert tick <= contract.MAX_TICKS
    return worker.Report(state, attempts, tuple(trace), tick)


USE_PLANNER = object()


class Transport:
    def __init__(self, reply=USE_PLANNER):
        self.calls = []
        self.reply = reply

    def __call__(self, request):
        self.calls.append(request)
        return dag.handle(request) if self.reply is USE_PLANNER else self.reply


def bounded_schedule(jobs):
    calls = 0

    def profile(frame, event, arg):
        nonlocal calls
        calls += event == "call"
        if calls > 100_000:
            raise RuntimeError("planner call budget exceeded")

    sys.setprofile(profile)
    try:
        return dag.schedule(jobs)
    finally:
        sys.setprofile(None)


class ContractTest(unittest.TestCase):
    def test_constants_jobs_and_names(self):
        fields = (contract.NAME_FIELD, contract.NEEDS_FIELD, contract.PRIORITY_FIELD, contract.RESOURCE_FIELD,
                  contract.JOBS_FIELD, contract.PLAN_FIELD, contract.ERROR_FIELD, contract.ORDERING)
        self.assertEqual(fields, ("name", "needs", "priority", "resource", "jobs", "plan", "error", "priority_desc_name_asc"))
        limits = (contract.MAX_JOBS, contract.MAX_NEEDS, contract.MAX_PRIORITY, contract.MAX_RESOURCES,
                  contract.MAX_SLOTS, contract.MAX_ATTEMPTS, contract.MAX_TICKS)
        self.assertEqual(limits, (256, 16, 1000, 16, 64, 8, 2**20))
        self.assertEqual(contract.OUTCOMES, ("ok", "fail", "preempt"))
        self.assertEqual(contract.STATES, ("done", "failed", "preempted", "cancelled"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_reply", "duplicate_job", "unknown_dependency", "cycle"))
        self.assertEqual(Job._fields, ("name", "needs", "priority", "resource"))
        self.assertEqual(ContractError("cycle", ("z", "a", "z")).jobs, ("a", "z", "z"))
        self.assertEqual(contract.error_reply("cycle", ("z", "a")), {"error": "cycle", "jobs": ["a", "z"]})
        for name in ("a", "z9", "a-b", "a_b", "a" * 32):
            self.assertTrue(contract.valid_name(name), name)
        for name in ("", "A", "1a", "-a", "a.b", "a b", "a" * 33, "a\n", "\u00e9", None, 1, b"a", Text("abc")):
            self.assertFalse(contract.valid_name(name), name)
        good = Job("a", ("b",), 0, "cpu")
        bad = [None, ("a", (), 0, "cpu"), Job("A", (), 0, "cpu"), Job("a", [], 0, "cpu"), Job("a", Tuple(), 0, "cpu"),
               Job("a", ("b", "b"), 0, "cpu"), Job("a", tuple(f"n{i}" for i in range(17)), 0, "cpu"),
               Job("a", ("B",), 0, "cpu"), Job("a", ([],), 0, "cpu"), Job("a", (), True, "cpu"), Job("a", (), 1.0, "cpu"),
               Job("a", (), -1, "cpu"), Job("a", (), 1001, "cpu"), Job("a", (), 0, Text("cpu"))]
        self.assertTrue(contract.valid_job(good))
        self.assertTrue(contract.valid_job(Job("a", ("a",), 1000, "cpu")))
        for job in bad:
            self.assertFalse(contract.valid_job(job), job)

    def test_request_and_plan_codecs(self):
        jobs = diamond()
        request = contract.encode_request(jobs)
        self.assertEqual(request["op"], "schedule")
        self.assertEqual(request["jobs"][0], {"name": "fetch", "needs": [], "priority": 1, "resource": "cpu"})
        self.assertEqual(contract.decode_request(request), tuple(jobs))
        self.assertEqual(contract.encode_plan(jobs), {"plan": request["jobs"]})
        self.assertEqual(contract.decode_plan(contract.encode_plan(jobs)), tuple(jobs))
        malformed = [None, [], {}, {**request, "op": "other"}, {**request, "op": Text("schedule")}, {**request, "extra": 1}, {"op": "schedule"},
                     {"op": "schedule", "jobs": []}, {"op": "schedule", "jobs": {}},
                     {"op": "schedule", "jobs": [{**request["jobs"][0], "priority": True}]}]
        for value in malformed:
            with self.subTest(request=value):
                refused(self, "malformed_request", (), contract.decode_request, value)
        bad_replies = [None, [], {}, {"plan": []}, {"plan": request["jobs"], "extra": 1},
                       {"plan": list(reversed(request["jobs"]))},
                       {"plan": [request["jobs"][0], request["jobs"][0]]}]
        for value in bad_replies:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", (), contract.decode_plan, value)
        invalid(self, [(contract.encode_request, (value,)) for value in (None, {}, [], jobs * 100)] +
                [(contract.encode_plan, (value,)) for value in (None, [], list(reversed(jobs)), jobs + jobs[:1])])

    def test_errors_and_backoff(self):
        reply = {"error": "cycle", "jobs": ["a", "b"]}
        self.assertEqual(contract.decode_error(reply), ("cycle", ("a", "b")))
        bad = [None, [], {}, {"error": "other", "jobs": []}, {"error": Text("cycle"), "jobs": []}, {"error": "cycle"}, {"error": "cycle", "jobs": ()},
               {"error": "cycle", "jobs": ["b", "a"]}, {"error": "cycle", "jobs": ["a", "a"]},
               {"error": "cycle", "jobs": [], "extra": 1}, {"error": "cycle", "jobs": ["A"]}]
        for value in bad:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", (), contract.decode_error, value)
        self.assertEqual([contract.backoff_ticks(value) for value in range(1, 9)], [2**value for value in range(1, 9)])
        invalid(self, [(contract.backoff_ticks, (value,)) for value in (0, -1, 9, True, 1.0, None)])


class PlannerTest(unittest.TestCase):
    def test_diamond_priorities_and_ties(self):
        self.assertEqual(dag.schedule(diamond()), tuple(reference_plan(diamond())))
        self.assertEqual([job.name for job in dag.schedule(diamond())], ["fetch", "lint", "build", "deploy"])
        jobs = [Job("b", (), 5, "cpu"), Job("a", (), 5, "cpu"), Job("c", (), 6, "cpu")]
        self.assertEqual([job.name for job in dag.schedule(jobs)], ["c", "a", "b"])
        jobs = [Job("z", (), 5, "cpu"), Job("a", (), 5, "cpu"), Job("b", ("a",), 5, "cpu")]
        self.assertEqual([job.name for job in dag.schedule(jobs)], ["a", "b", "z"])

    def test_seeded_permutations_match_reference(self):
        for seed in range(12):
            jobs = random_dag(seed)
            expected = reference_plan(jobs)
            for permutation in range(12):
                shuffled = list(jobs)
                random.Random(seed * 100 + permutation).shuffle(shuffled)
                with self.subTest(seed=seed, permutation=permutation):
                    self.assertEqual(dag.schedule(shuffled), expected)

    def test_exact_graph_errors_and_bounded_cycles(self):
        jobs = diamond()
        refused(self, "duplicate_job", ("build", "fetch"), dag.schedule, jobs + [jobs[1], jobs[0]])
        refused(self, "duplicate_job", ("fetch",), dag.schedule, jobs + [jobs[0], Job("x", ("missing",), 0, "cpu")])
        unknown = [Job("a", ("missing",), 0, "cpu"), Job("b", ("also_missing",), 0, "cpu"), Job("c", (), 0, "cpu")]
        refused(self, "unknown_dependency", ("a", "b"), dag.schedule, unknown)
        cyclic = [Job("a", ("c",), 0, "cpu"), Job("b", ("a",), 0, "cpu"), Job("c", ("b",), 0, "cpu"),
                  Job("d", ("c",), 0, "cpu"), Job("e", (), 0, "cpu")]
        refused(self, "cycle", ("a", "b", "c", "d"), dag.schedule, cyclic)
        refused(self, "cycle", ("a",), bounded_schedule, [Job("a", ("a",), 0, "cpu")])
        ring = [Job(f"r{i:03d}", (f"r{(i - 1) % 256:03d}",), 0, "cpu") for i in range(256)]
        refused(self, "cycle", tuple(job.name for job in ring), bounded_schedule, ring)
        invalid(self, [(dag.schedule, (value,)) for value in (None, {}, [], diamond() * 100)])

    def test_handle_replies(self):
        self.assertEqual(dag.handle(contract.encode_request(diamond())), contract.encode_plan(dag.schedule(diamond())))
        for request in (None, {}, {"op": "bad", "jobs": []}):
            self.assertEqual(dag.handle(request), {"error": "malformed_request", "jobs": []})
        duplicate = diamond() + diamond()[:1]
        self.assertEqual(dag.handle(contract.encode_request(duplicate)), {"error": "duplicate_job", "jobs": ["fetch"]})
        cyclic = [Job("a", ("a",), 0, "cpu")]
        self.assertEqual(dag.handle(contract.encode_request(cyclic)), {"error": "cycle", "jobs": ["a"]})


class WorkerTest(unittest.TestCase):
    def assert_capacity(self, jobs, report, capacity):
        resources = {job.name: job.resource for job in jobs}
        counts = Counter((tick, resources[name]) for tick, name, attempt, result in report.trace)
        for key, count in counts.items():
            self.assertLessEqual(count, capacity[key[1]])

    def test_diamond_trace_capacity_and_single_transport(self):
        transport = Transport()
        pool = worker.WorkerPool(transport, {"cpu": 1, "io": 1}, lambda name, attempt, tick: "ok")
        report = pool.run(diamond())
        expected = reference_run(reference_plan(diamond()), {"cpu": 1, "io": 1}, lambda name, attempt, tick: "ok", 3)
        self.assertEqual(report, expected)
        self.assertEqual(worker.Report._fields, ("status", "attempts", "trace", "ticks"))
        self.assertEqual([entry[:3] for entry in report.trace], [(0, "fetch", 1), (1, "lint", 1), (1, "build", 1), (2, "deploy", 1)])
        self.assertEqual(transport.calls, [contract.encode_request(diamond())])
        self.assert_capacity(diamond(), report, {"cpu": 1, "io": 1})

    def test_retry_exhaustion_preempt_and_cancellation(self):
        calls = []

        def outcome(name, attempt, tick):
            calls.append((name, attempt, tick))
            return "fail" if name == "fetch" and attempt == 1 else "preempt" if name == "build" else "ok"

        report = worker.WorkerPool(Transport(), {"cpu": 2, "io": 1}, outcome).run(diamond())
        self.assertEqual(report.status, {"fetch": "done", "lint": "done", "build": "preempted", "deploy": "cancelled"})
        self.assertEqual(report.attempts["deploy"], 0)
        self.assertEqual(report.trace[1], (2, "fetch", 2, "ok"))
        self.assertEqual(calls.count(("fetch", 1, 0)), 1)
        always_fail = worker.WorkerPool(Transport(), {"cpu": 1}, lambda name, attempt, tick: "fail", 3)
        failed = always_fail.run([Job("fetch", (), 0, "cpu")])
        self.assertEqual([entry[:3] for entry in failed.trace], [(0, "fetch", 1), (2, "fetch", 2), (6, "fetch", 3)])
        self.assertEqual((failed.status, failed.ticks), ({"fetch": "failed"}, 7))
        chain = [Job("fetch", (), 0, "cpu"), Job("build", ("fetch",), 0, "cpu"),
                 Job("lint", ("build",), 0, "cpu"), Job("deploy", ("lint",), 0, "cpu")]
        cancelled = worker.WorkerPool(Transport(), {"cpu": 1}, outcome, 1).run(chain)
        self.assertEqual(cancelled.status, {"fetch": "failed", "build": "cancelled", "lint": "cancelled", "deploy": "cancelled"})
        self.assertEqual(cancelled.attempts, {"fetch": 1, "build": 0, "lint": 0, "deploy": 0})

    def test_seeded_random_dags_match_independent_simulator(self):
        for seed in range(30):
            jobs = random_dag(1000 + seed, 18)
            plan = reference_plan(jobs)
            capacity = {"cpu": 1 + seed % 3, "io": 1 + (seed + 1) % 3}
            salt = seed * 17 + 3

            def outcome(name, attempt, tick):
                roll = (sum(map(ord, name)) + salt + attempt * 7 + tick * 3) % 13
                return "preempt" if roll == 0 else "fail" if roll < 5 else "ok"

            max_attempts = 2 + seed % 3
            transport = Transport()
            report = worker.WorkerPool(transport, capacity, outcome, max_attempts).run(jobs)
            expected = reference_run(plan, capacity, outcome, max_attempts)
            with self.subTest(seed=seed):
                self.assertEqual(report, expected)
                self.assertEqual(transport.calls, [contract.encode_request(jobs)])
                self.assert_capacity(jobs, report, capacity)
                for name, count in report.attempts.items():
                    self.assertEqual([entry[2] for entry in report.trace if entry[1] == name], list(range(1, count + 1)))

    def test_wire_refusals_and_bad_replies(self):
        cyclic = [Job("a", ("b",), 0, "cpu"), Job("b", ("a",), 0, "cpu")]
        with self.assertRaises(ContractError) as caught:
            worker.WorkerPool(Transport(), {"cpu": 1}, lambda name, attempt, tick: "ok").run(cyclic)
        self.assertEqual((caught.exception.code, caught.exception.jobs), ("cycle", ("a", "b")))
        jobs = diamond()
        raw_plan = {"plan": [dict(item) for item in contract.encode_request(jobs)["jobs"]]}
        raw_plan["plan"][1], raw_plan["plan"][0] = raw_plan["plan"][0], raw_plan["plan"][1]
        wrong_set = contract.encode_plan([Job("other", (), 0, "cpu")])
        altered = [
            contract.encode_plan([jobs[0], jobs[2], jobs[1]._replace(priority=6), jobs[3]]),
            contract.encode_plan([jobs[0], jobs[2], jobs[1]._replace(resource="io"), jobs[3]]),
            contract.encode_plan([jobs[0], jobs[2], jobs[1], jobs[3]._replace(needs=("build",))]),
        ]
        bad = [None, [], {"error": "unknown", "jobs": []}, {"error": "cycle", "jobs": [], "extra": 1}, {},
               {"plan": []}, wrong_set, raw_plan] + altered
        calls = []

        def outcome(name, attempt, tick):
            calls.append((name, attempt, tick))
            return "ok"

        for reply in bad:
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                worker.WorkerPool(Transport(reply), {"cpu": 1, "io": 1}, outcome).run(jobs)
        self.assertEqual(calls, [])

    def test_noncanonical_plan_order_controls_contended_trace(self):
        fetch, build, lint, deploy = diamond()
        lint = lint._replace(resource="cpu")
        jobs = (fetch, lint, build, deploy)
        transport = Transport(contract.encode_plan((fetch, build, lint, deploy)))
        report = worker.WorkerPool(transport, {"cpu": 1}, lambda name, attempt, tick: "ok").run(jobs)
        self.assertEqual(report.trace, ((0, "fetch", 1, "ok"), (1, "build", 1, "ok"),
                                        (2, "lint", 1, "ok"), (3, "deploy", 1, "ok")))
        self.assertEqual(transport.calls, [contract.encode_request(jobs)])

    def test_pool_reuse_after_mid_run_fault(self):
        jobs = diamond()
        transport = Transport()
        fault_pending = True
        calls = []

        def outcome(name, attempt, tick):
            nonlocal fault_pending
            calls.append((name, attempt, tick))
            if name == "build" and fault_pending:
                fault_pending = False
                raise LookupError("runner")
            return "ok"

        pool = worker.WorkerPool(transport, {"cpu": 1, "io": 1}, outcome)
        with self.assertRaises(LookupError):
            pool.run(jobs)
        self.assertEqual(calls, [("fetch", 1, 0), ("lint", 1, 1), ("build", 1, 1)])
        calls.clear()
        report = pool.run(jobs)
        expected = reference_run(reference_plan(jobs), {"cpu": 1, "io": 1}, lambda name, attempt, tick: "ok", 3)
        self.assertEqual(report, expected)
        self.assertEqual(calls, [(name, attempt, tick) for tick, name, attempt, _ in expected.trace])
        self.assertEqual(transport.calls, [contract.encode_request(jobs), contract.encode_request(jobs)])

    def test_runner_errors_transport_errors_and_validation(self):
        jobs = diamond()
        for result in (None, "other", True, 0, Text("ok")):
            with self.subTest(result=result), self.assertRaises(RuntimeError):
                worker.WorkerPool(Transport(), {"cpu": 1, "io": 1}, lambda name, attempt, tick: result).run(jobs)

        def explode(request):
            raise LookupError("transport")

        with self.assertRaises(LookupError):
            worker.WorkerPool(explode, {"cpu": 1, "io": 1}, lambda name, attempt, tick: "ok").run(jobs)

        def runner_explode(name, attempt, tick):
            raise LookupError("runner")

        with self.assertRaises(LookupError):
            worker.WorkerPool(Transport(), {"cpu": 1, "io": 1}, runner_explode).run(jobs)
        transport = Transport()
        good_runner = lambda name, attempt, tick: "ok"
        constructors = [(worker.WorkerPool, (None, {"cpu": 1}, good_runner)),
                        (worker.WorkerPool, (transport, [], good_runner)), (worker.WorkerPool, (transport, {}, good_runner)),
                        (worker.WorkerPool, (transport, {"cpu": 0}, good_runner)),
                        (worker.WorkerPool, (transport, {"cpu": True}, good_runner)),
                        (worker.WorkerPool, (transport, {"cpu": 65}, good_runner)),
                        (worker.WorkerPool, (transport, {"A": 1}, good_runner)),
                        (worker.WorkerPool, (transport, {"cpu": 1.0}, good_runner)),
                        (worker.WorkerPool, (transport, {"cpu": 1}, None)),
                        (worker.WorkerPool, (transport, {"cpu": 1}, good_runner, 0)),
                        (worker.WorkerPool, (transport, {"cpu": 1}, good_runner, 9)),
                        (worker.WorkerPool, (transport, {"cpu": 1}, good_runner, True))]
        invalid(self, constructors)
        runs = [(worker.WorkerPool(transport, {"cpu": 1, "io": 1}, good_runner).run, (value,))
                for value in (None, {}, [], jobs * 100, [Job("A", (), 0, "cpu")])]
        runs.append((worker.WorkerPool(transport, {"cpu": 1}, good_runner).run, (jobs,)))
        invalid(self, runs)
        self.assertEqual(transport.calls, [])
        capacity = {"cpu": 1, "io": 1}
        pool = worker.WorkerPool(Transport(), capacity, good_runner)
        capacity["cpu"] = 0
        self.assertEqual(pool.run(jobs).status["deploy"], "done")


if __name__ == "__main__":
    unittest.main()
'''
