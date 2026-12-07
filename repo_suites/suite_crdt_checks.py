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
        if row["kind"] != "send" or row["seat"] != "replica" or data.get("to") != "sync":
            continue
        try:
            body = json.loads(data.get("text", ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "wire-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "sync" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_replica(ctx, path, wanted, failures):
    publisher = added(ctx, "replica", "wire-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "replica", "wire-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "replica", done, publisher["seq"] if publisher else 0)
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
    published, note = check_replica(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "sync", "anti-entropy", ["wire-contract"])
    if consumer is None:
        failures.append("sync_add_invalid")
    consumed = rows(ctx, "task_done", "sync", "anti-entropy")
    if len(consumed) != 1:
        return failures + ["sync_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("sync_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("sync_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "sync", done, after) is None:
        failures.append("sync_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("sync_result_invalid")
    return failures
'''

CONVERGENCE_TEST = r'''import itertools
import unittest

from crdt_cases import *
import crdt.reconciler as reconciler_module

class ReconcilerScripted(unittest.TestCase):
    def failing(self, code, sent, wire, method, *args):
        with self.assertRaises(RuntimeError if code is None else ContractError) as caught:
            getattr(wire.reconciler(), method)(*args)
        self.assertEqual((getattr(caught.exception, "code", None), wire.sent()), (code, sent))
    def test_constants_and_validation(self):
        self.assertEqual(reconciler_module.MAX_ROUNDS, 3)
        send = Store("a", ("a",)).handle
        bad = [None, {}, [("a", send)], Map(a=send), {"A": send}, {"a": None}, {"a": 5}, {1: send}, {Text("a"): send}, {"a": send, "": send},
               {f"r{index}": send for index in range(9)}]
        invalid(self, [(Reconciler, (item,)) for item in bad])
        wire = Wire(a=[], b=[])
        rec = wire.reconciler()
        pairs = (("a", "a"), ("a", "c"), ("c", "a"), (None, "a"), ("a", None), (Text("a"), "b"), ("a", 5))
        invalid(self, [(rec.sync, args) for args in pairs] + [(rec.compact, (bad,)) for bad in BAD_TIMES])
        self.assertEqual(wire.log, [])
    def test_digests_are_read_in_order_and_examined(self):
        marks = {"a": 1, "b": 0, "c": 2}
        wire = Wire(**{name: [view(name, marks, 4)] for name in "cab"})
        views = wire.reconciler().digests()
        self.assertEqual((views, wire.log), ({name: Digest(name, 4, marks, 0, 0, HEX) for name in ABC}, [(name, DIGEST) for name in ABC]))
        self.assertEqual({type(item) for item in views.values()}, {Digest})
        replies = (("unknown_replica", view("b", ZERO)), ("unknown_replica", view("a", {"a": 0})), ("unknown_replica", view("a", ZERO3)),
                   ("malformed_digest", {**view("a", ZERO), "live": -1}), ("malformed_digest", {}), ("malformed_digest", FRAME),
                   ("delta_gap", {"error": "delta_gap"}), (None, {"error": "mystery"}), (None, {"error": "delta_gap", "extra": 1}), (None, {"error": 5}),
                   (None, {"error": ["delta_gap"]}), (None, None), (None, "digest"), (None, [view("a", ZERO)]))
        for code, reply in replies:
            with self.subTest(reply=reply):
                self.failing(code, "a", Wire(a=[reply], b=[view("b", ZERO)]), "digests")
        self.failing("unknown_replica", "ab", Wire(a=[view("a", ZERO3)], b=[view("a", ZERO3)], c=[view("c", ZERO3)]), "digests")
    def test_sync_examines_the_digest_the_frame_and_the_replies(self):
        wire = Wire(a=[FRAME], b=[view("b", ZERO), {"applied": 1}])
        self.assertEqual((wire.reconciler().sync("a", "b"), wire.log), (1, [("b", DIGEST), ("a", DELTA), ("b", {"op": "apply", "delta": FRAME})]))
        marks = {"a": 3, "b": 4}
        late = {"source": "a", "horizon": 5, "since": marks, "upto": {"a": 4, "b": 4}, "entries": [member("k", "s1:5:a:4")]}
        wire = Wire(a=[late], b=[view("b", marks, 5), {"applied": 0}])
        self.assertEqual((wire.reconciler().sync("a", "b"), wire.log[1:]), (0, [("a", {"op": "delta", "since": marks}), ("b", {"op": "apply", "delta": late})]))
        frames = (("unknown_replica", {**FRAME, "source": "b"}), ("unknown_replica", {**FRAME, "source": "b", "since": AHEAD, "entries": []}),
                  ("unknown_replica", {**FRAME, "since": ZERO3, "upto": {**ZERO3, "a": 1}}), ("unknown_replica", {**FRAME, "since": {"a": 0}, "upto": {"a": 1}}),
                  ("delta_gap", {**FRAME, "since": AHEAD, "entries": []}), ("delta_gap", {**FRAME, "since": AHEAD, "horizon": 2, "entries": []}),
                  ("invalid_horizon", {**FRAME, "horizon": 1}), ("malformed_delta", {**FRAME, "extra": 1}), ("malformed_delta", {**FRAME, "entries": [member("k", "1@a@1", "v")]}),
                  ("stale_tombstone", {**FRAME, "horizon": 2, "entries": [member("k", S1)]}), ("unknown_replica", {**FRAME, "entries": [member("k", "s1:1:c:1", "v")]}),
                  ("stale_write", {"error": "stale_write"}), (None, {"error": "conflict"}), (None, ["frame"]), (None, None))
        for code, reply in frames:
            with self.subTest(reply=reply):
                self.failing(code, "ba", Wire(a=[reply], b=[view("b", ZERO)]), "sync", "a", "b")
        counts = (("delta_gap", {"error": "delta_gap"}), (None, {"applied": 1, "extra": 1}), (None, {"applied": -1}), (None, {"applied": True}),
                  (None, {"applied": "1"}), (None, {"collected": 1}), (None, {}), (None, 1), (None, {"error": "delta_gap", "applied": 1}))
        for code, reply in counts:
            with self.subTest(reply=reply):
                self.failing(code, "bab", Wire(a=[FRAME], b=[view("b", ZERO), reply]), "sync", "a", "b")
        digests = (("unknown_replica", view("a", ZERO)), ("unknown_replica", view("b", ZERO3)), ("malformed_digest", FRAME),
                   ("invalid_horizon", {"error": "invalid_horizon"}), (None, {"error": "invalid_horizon", "extra": 1}))
        for code, reply in digests:
            with self.subTest(reply=reply):
                self.failing(code, "b", Wire(a=[FRAME], b=[reply]), "sync", "a", "b")
    def test_converge_rounds_and_reports(self):
        same = Wire(a=[view("a", ZERO)], b=[view("b", ZERO)])
        self.assertEqual((same.reconciler().converge(), same.log), ({"rounds": 0, "transfers": 0, "applied": 0, "checksum": HEX}, [("a", DIGEST), ("b", DIGEST)]))
        self.failing("digest_mismatch", "ab", Wire(a=[view("a", ZERO)], b=[view("b", ZERO, 0, "1" * 64)]), "converge")
        self.failing("invalid_horizon", "ab", Wire(a=[view("a", AHEAD, 1)], b=[view("b", ZERO)]), "converge")
        self.failing("invalid_horizon", "ab", Wire(a=[view("a", ZERO, 1)], b=[view("b", ZERO, 2)]), "converge")
        self.failing("delta_gap", "aba", Wire(a=[view("a", AHEAD), {"error": "delta_gap"}], b=[view("b", ZERO)]), "converge")
        self.failing(None, "abab", Wire(a=[view("a", AHEAD), FRAME], b=[view("b", ZERO), {"applied": None}]), "converge")
        rounds = lambda last: Wire(a=[view("a", AHEAD), FRAME] * 3 + [view("a", AHEAD)], b=[view("b", ZERO), {"applied": 2}] * 3 + [last])
        self.failing("digest_mismatch", "abab" * 3 + "ab", rounds(view("b", ZERO)), "converge")
        self.failing("digest_mismatch", "abab" * 3 + "ab", rounds(view("b", AHEAD, 0, "1" * 64)), "converge")
        slow = rounds(view("b", AHEAD))
        report = slow.reconciler().converge()
        self.assertEqual((report, type(report), slow.sent()), ({"rounds": 3, "transfers": 3, "applied": 6, "checksum": HEX}, dict, "abab" * 3 + "ab"))
    def test_compact_examines_the_cluster_and_the_replies(self):
        done = Wire(a=[view("a", AHEAD, 2), {"collected": 3}], b=[view("b", AHEAD, 2), {"collected": 0}])
        request = {"op": "compact", "gc_before": 2}
        self.assertEqual((done.reconciler().compact(2), done.log[2:]), ({"a": 3, "b": 0}, [("a", request), ("b", request)]))
        for other in (view("b", AHEAD, 3), view("b", ZERO, 2), view("b", AHEAD, 2, "1" * 64)):
            self.failing("digest_mismatch", "ab", Wire(a=[view("a", AHEAD, 2)], b=[other]), "compact", 9)
        self.failing("invalid_horizon", "ab", Wire(a=[view("a", AHEAD, 2)], b=[view("b", AHEAD, 2)]), "compact", 1)
        for code, reply in (("invalid_horizon", {"error": "invalid_horizon"}), (None, {"collected": -1}), (None, {"collected": True}), (None, {"applied": 0}),
                            (None, {"collected": 1, "extra": 1}), (None, None)):
            with self.subTest(reply=reply):
                self.failing(code, "aba", Wire(a=[view("a", AHEAD, 2), reply], b=[view("b", AHEAD, 2)]), "compact", 2)

    def test_converge_uses_every_watermark_not_only_the_sources_own(self):
        left, total = {"a": 0, "b": 1}, {"a": 1, "b": 1}
        first = {"source": "a", "horizon": 0, "since": dict(AHEAD), "upto": dict(total), "entries": []}
        second = {"source": "b", "horizon": 0, "since": dict(left), "upto": dict(total), "entries": []}
        wire = Wire(a=[view("a", left), first, {"applied": 0}, view("a", total)],
                    b=[view("b", AHEAD), {"applied": 0}, second, view("b", total)])
        report = wire.reconciler().converge()
        self.assertEqual(report, {"rounds": 1, "transfers": 2, "applied": 0, "checksum": HEX})
        self.assertEqual(wire.sent(), "ababbaab")
        requests = [request for _, request in wire.log if request["op"] == "delta"]
        self.assertEqual([request["since"] for request in requests], [AHEAD, left])
    def test_sync_detaches_since_and_forwards_the_original_frame(self):
        frame, requests = copy.deepcopy(FRAME), []
        def source(request):
            requests.append(copy.deepcopy(request))
            request["since"]["a"] = 9
            return frame
        def target(request):
            requests.append(copy.deepcopy(request))
            if request["op"] == "digest":
                return view("b", ZERO)
            self.assertEqual(request["op"], "apply")
            self.assertIs(request["delta"], frame)
            return {"applied": 1}
        rec = Reconciler({"a": source, "b": target})
        self.assertEqual(rec.sync("a", "b"), 1)
        self.assertEqual(requests, [DIGEST, DELTA, {"op": "apply", "delta": FRAME}])
    def test_converge_rechecks_horizons_after_transfers(self):
        wire = Wire(a=[view("a", AHEAD), FRAME, view("a", AHEAD, 2)],
                    b=[view("b", ZERO), {"applied": 1}, view("b", AHEAD)])
        self.failing("invalid_horizon", "ababab", wire, "converge")
    def test_compact_uses_only_the_published_convergence_state(self):
        wire = Wire(a=[view("a", AHEAD, 2), {"collected": 0}], b=[view("b", ZERO, 2)])
        self.failing("digest_mismatch", "ab", wire, "compact", 1)
        counts = Wire(a=[view("a", AHEAD, 2, HEX, 1, 0), {"collected": 0}],
                      b=[view("b", AHEAD, 2, HEX, 0, 1), {"collected": 0}])
        self.assertEqual(counts.reconciler().compact(2), {"a": 0, "b": 0})
        self.assertEqual(counts.sent(), "abab")
    def test_sync_propagates_an_apply_refusal(self):
        wire = Wire(a=[FRAME], b=[view("b", ZERO), {"error": "delta_gap"}])
        self.failing("delta_gap", "bab", wire, "sync", "a", "b")

class ReconcilerLive(unittest.TestCase):
    def test_converge_follows_the_plan_of_the_round(self):
        mesh = Mesh(0, ABC)
        mesh.stores["a"].put("ka", "v", 1)
        mesh.stores["b"].put("kb", "v", 1)
        report, wanted = mesh.reconciler.converge(), (entry("ka", "v", 1, "a", 1), entry("kb", "v", 1, "b", 1))
        self.assertEqual(report, {"rounds": 1, "transfers": 4, "applied": 4, "checksum": checksum(0, wanted)})
        self.assertEqual([store.entries() for store in mesh.stores.values()], [wanted] * 3)
        digests, plan = [(name, "digest") for name in ABC], (("a", "b"), ("a", "c"), ("b", "a"), ("b", "c"))
        moves = [step for source, target in plan for step in ((source, "delta"), (target, "apply"))]
        self.assertEqual(mesh.ops(), digests + moves + digests)
        sinces = [request["since"] for _, request in mesh.log if request["op"] == "delta"]
        self.assertEqual(sinces, [{"a": 0, "b": 1, "c": 0}, ZERO3, {"a": 1, "b": 0, "c": 0}, ZERO3])
        self.assertEqual(mesh.reconciler.converge(), {**report, "rounds": 0, "transfers": 0, "applied": 0})
    def test_sync_and_compact_need_matching_horizons(self):
        mesh = Mesh(0, AB)
        left, right, rec = mesh.stores["a"], mesh.stores["b"], mesh.reconciler
        left.put("k", "v", 1)
        left.delete("gone", 4)
        right.put("k", "w", 1)
        refused(self, "digest_mismatch", rec.compact, 5)
        self.assertEqual(mesh.ops(), [("a", "digest"), ("b", "digest")])
        self.assertEqual((rec.sync("a", "b"), rec.sync("a", "b"), rec.sync("b", "a"), rec.sync("b", "a")), (1, 0, 1, 0))
        self.assertEqual((left.get("k"), left.entries()), ("w", right.entries()))
        start = len(mesh.log)
        self.assertEqual((rec.compact(4), rec.compact(5), rec.compact(5)), ({"a": 0, "b": 0}, {"a": 1, "b": 1}, {"a": 0, "b": 0}))
        self.assertEqual(mesh.ops(start)[:4], [("a", "digest"), ("b", "digest"), ("a", "compact"), ("b", "compact")])
        self.assertEqual(mesh.log[start + 2][1], {"op": "compact", "gc_before": 4})
        start = len(mesh.log)
        refused(self, "invalid_horizon", rec.compact, 4)
        self.assertEqual((mesh.ops(start), left.entries(), left.digest().horizon), ([("a", "digest"), ("b", "digest")], right.entries(), 5))
        left.put("n", "v", 9)
        left.compact(7)
        for call, args in ((rec.sync, ("a", "b")), (rec.sync, ("b", "a")), (rec.converge, ())):
            start = len(mesh.log)
            refused(self, "invalid_horizon", call, *args)
            self.assertNotIn("apply", [op for _, op in mesh.ops(start)])
        refused(self, "digest_mismatch", rec.compact, 9)
        self.assertEqual((right.get("n"), right.compact(7), rec.converge()["applied"], right.get("n"), rec.compact(9)), (None, 0, 1, "v", {"a": 0, "b": 0}))

class BoundaryCases(unittest.TestCase):
    def test_equal_time_conflicts_use_full_stamp_order(self):
        left, right = pair()
        for _ in range(8):
            left.put("filler", "v", 6)
        left.put("counter", "a9", 6)
        left.put("counter", "a10", 6)
        left.delete("replica", 6)
        right.put("replica", "b1", 6)
        from_left, from_right = left.delta(ZERO), right.delta(ZERO)
        self.assertEqual((left.apply(from_right), right.apply(from_left)), (1, 2))
        self.assertEqual((left.get("counter"), left.get("replica")), ("a10", "b1"))
        self.assertEqual((left.entries(), left.digest().watermarks), (right.entries(), right.digest().watermarks))
        self.assertEqual(left.digest().watermarks, {"a": 11, "b": 1})
    def test_watermark_only_progress_keeps_late_frames_harmless(self):
        target = Store("b", AB)
        newest = Delta("a", 0, ZERO, {"a": 2, "b": 0}, (entry("k", "new", 9, "a", 2),))
        progress = Delta("a", 0, {"a": 2, "b": 0}, {"a": 3, "b": 0}, ())
        late = Delta("a", 0, ZERO, dict(AHEAD), (entry("k", "old", 4, "a", 1),))
        self.assertEqual((target.apply(newest), target.apply(progress)), (1, 0))
        self.assertEqual(target.digest(), Digest("b", 0, {"a": 3, "b": 0}, 1, 0, checksum(0, newest.entries)))
        settled = snapshot(target)
        self.assertEqual((target.apply(late), target.get("k"), snapshot(target)), (0, "new", settled))
    def test_compact_stops_after_nonfirst_replica_refusal(self):
        mesh = Mesh(0, ABC)
        mesh.stores["a"].delete("gone", 1)
        mesh.reconciler.converge()
        transports = {name: mesh.link(name) for name in ABC}
        middle = transports["b"]
        def refuse_middle(request):
            if request["op"] == "compact":
                mesh.log.append(("b", copy.deepcopy(request)))
                return {"error": "invalid_horizon"}
            return middle(request)
        transports["b"] = refuse_middle
        start = len(mesh.log)
        refused(self, "invalid_horizon", Reconciler(transports).compact, 2)
        expected = [(name, "digest") for name in ABC] + [("a", "compact"), ("b", "compact")]
        self.assertEqual(mesh.ops(start), expected)
        self.assertEqual([store.digest().horizon for store in mesh.stores.values()], [2, 0, 0])
        tombstone = (entry("gone", None, 1, "a", 1),)
        self.assertEqual([store.entries() for store in mesh.stores.values()], [(), tombstone, tombstone])

class Laws(unittest.TestCase):
    SEEDS = (7, 404, 2025)
    def deliver(self, mesh, target, wire):
        store, marks = mesh.stores[target], mesh.marks(target)
        before = snapshot(store)
        reply = store.handle({"op": "apply", "delta": copy.deepcopy(wire)})
        if any(wire["since"][name] > marks[name] for name in NODES):
            mesh.gaps += 1
            return self.assertEqual((reply, snapshot(store)), ({"error": "delta_gap"}, before))
        after = snapshot(store)
        merged = {name: max(marks[name], wire["upto"][name]) for name in NODES}
        self.assertEqual((reply, after[0][0], mesh.marks(target)), ({"applied": len(set(after[0][0]) - set(before[0][0]))}, winners(mesh.writes, merged), merged))
        self.assertEqual((store.handle({"op": "apply", "delta": wire}), snapshot(store)), ({"applied": 0}, after))
    def forecast(self, mesh, plan):
        marks, applied = {name: mesh.marks(name) for name in NODES}, 0
        for source, target in plan:
            merged = {name: max(marks[source][name], marks[target][name]) for name in NODES}
            applied += len(set(winners(mesh.writes, merged)) - set(winners(mesh.writes, marks[target])))
            marks[target] = merged
        return applied
    def settle(self, mesh, horizon):
        views = {name: mesh.marks(name) for name in NODES}
        plan = [(source, target) for source in NODES for target in NODES if any(views[source][name] > views[target][name] for name in NODES)]
        final, start, applied = winners(mesh.writes, mesh.total(), horizon), len(mesh.log), self.forecast(mesh, plan)
        report = mesh.reconciler.converge()
        self.assertEqual(report, {"rounds": min(1, len(plan)), "transfers": len(plan), "applied": applied, "checksum": checksum(horizon, final)})
        self.assertEqual(sum(op == "apply" for _, op in mesh.ops(start)), len(plan))
        live = sum(item.value is not None for item in final)
        for name, store in mesh.stores.items():
            self.assertEqual((store.entries(), store.digest()), (final, Digest(name, horizon, mesh.total(), live, len(final) - live, report["checksum"])))
        self.assertEqual(mesh.reconciler.converge(), {**report, "rounds": 0, "transfers": 0, "applied": 0})
        return final, report
    def scenario(self, seed):
        mesh, frames = Mesh(seed), []
        for _ in range(12):
            mesh.write(5)
            source, target, other = mesh.rng.sample(NODES, 3)
            since = mesh.rng.choice((dict(NONE), mesh.marks(target), mesh.marks(other)))
            frames.append(mesh.stores[source].handle({"op": "delta", "since": since}))
            for wire in mesh.rng.sample(frames, min(3, len(frames))):
                self.deliver(mesh, mesh.rng.choice(NODES), wire)
        first, report = self.settle(mesh, 0)
        horizon = mesh.rng.randint(2, 4)
        doomed = sum(item.value is None and item.stamp.timestamp < horizon for item in first)
        self.assertEqual(mesh.reconciler.compact(horizon), dict.fromkeys(NODES, doomed))
        before = snapshot(*mesh.stores.values())
        for store in mesh.stores.values():
            self.assertEqual({store.handle({"op": "apply", "delta": wire})["error"] for wire in frames}, {"invalid_horizon"})
            refused(self, "stale_write", store.put, KEYS[0], "late", horizon - 1)
            refused(self, "stale_write", store.delete, KEYS[1], horizon - 1)
        self.assertEqual(snapshot(*mesh.stores.values()), before)
        mesh.write(15, horizon, horizon + 3)
        second, again = self.settle(mesh, horizon)
        graves = sum(item.value is None for item in second)
        self.assertEqual(mesh.reconciler.compact(horizon + 9), dict.fromkeys(NODES, graves))
        last = tuple(item for item in second if item.value is not None)
        self.assertEqual({store.entries() for store in mesh.stores.values()}, {last})
        self.assertEqual({store.digest().checksum for store in mesh.stores.values()}, {checksum(horizon + 9, last)})
        return report, again, doomed, graves, last, mesh.gaps, mesh.log
    def test_seeded_schedules_converge_to_the_model_and_repeat(self):
        runs = {}
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                runs[seed] = self.scenario(seed)
                self.assertEqual(self.scenario(seed), runs[seed])
        self.assertEqual(len({run[0]["checksum"] for run in runs.values()}), len(self.SEEDS))
        self.assertTrue(all(run[5] > 0 and run[2] + run[3] > 0 for run in runs.values()))
    def test_merge_is_commutative_associative_and_idempotent(self):
        def join(*wires):
            store = Store("dog", NODES)
            for wire in wires:
                self.assertEqual(set(store.handle({"op": "apply", "delta": wire})), {"applied"})
            return store
        relay = lambda store: store.handle({"op": "delta", "since": dict(NONE)})
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                mesh = Mesh(seed)
                mesh.write(40)
                x, y, z = frames = [mesh.full(name) for name in NODES[:3]]
                wanted = [(winners(mesh.writes, mesh.total()), join(*frames).digest())]
                self.assertEqual(wanted[0][1].watermarks, mesh.total())
                for order in itertools.permutations(frames):
                    self.assertEqual(snapshot(join(*order)), wanted)
                    self.assertEqual(snapshot(join(*order, *order[::-1], order[1])), wanted)
                self.assertEqual((snapshot(join(relay(join(x, y)), z)), snapshot(join(x, relay(join(y, z))))), (wanted, wanted))
                self.assertEqual((snapshot(join(x, x)), snapshot(join(relay(join(x)), x))), (snapshot(join(x)),) * 2)
                ant, bee = mesh.stores["ant"], mesh.stores["bee"]
                self.assertEqual(ant.handle({"op": "apply", "delta": relay(ant)}), {"applied": 0})
                ant.handle({"op": "apply", "delta": y})
                bee.handle({"op": "apply", "delta": x})
                self.assertEqual((ant.entries(), ant.digest().watermarks, ant.digest().checksum), (bee.entries(), bee.digest().watermarks, bee.digest().checksum))
                self.assertEqual(ant.entries(), winners(mesh.writes, {**mesh.total(), "cat": 0}))

if __name__ == "__main__":
    unittest.main()
'''
