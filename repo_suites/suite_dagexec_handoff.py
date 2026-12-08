from __future__ import annotations

from . import suite_dagexec_data as data

NAME = "dag-scheduler-deadlock"
CONTRACT_TASK = "executor-contract"
CONSUMER_TASK = "dag-graph"
EXECUTOR_PATH = "dagexec/executor.py"
WIRE = {"dispatch_method": "dispatch", "heartbeat_method": "heartbeat", "finish_method": "finish",
        "cancel_method": "cancel", "ticket_fields": "job_attempt", "protocol": "dagexec_v1"}

GOLD_EXECUTOR = '''PROTOCOL = "dagexec_v1"


class Executor:
    def __init__(self, graph, capacity, ttl):
        if type(capacity) is not int or capacity < 1 or type(ttl) is not int or ttl < 1:
            raise ValueError("capacity and ttl must be positive integers")
        self._graph = graph
        self._capacity = capacity
        self._ttl = ttl
        self._leases = {}

    def _expire(self, now):
        for job, (_, deadline) in tuple(self._leases.items()):
            if deadline <= now:
                del self._leases[job]
                self._graph.finish(job, False, now)

    def _valid(self, job, attempt):
        lease = self._leases.get(job)
        return lease is not None and lease[0] == attempt

    def dispatch(self, now):
        self._expire(now)
        tickets = []
        free = self._capacity - len(self._leases)
        if free:
            for job in self._graph.ready(now)[:free]:
                attempt = self._graph.start(job)
                self._leases[job] = (attempt, now + self._ttl)
                tickets.append((job, attempt))
        return tickets

    def heartbeat(self, job, attempt, now):
        self._expire(now)
        if not self._valid(job, attempt):
            return False
        self._leases[job] = (attempt, now + self._ttl)
        return True

    def finish(self, job, attempt, ok, now):
        self._expire(now)
        if not self._valid(job, attempt):
            return False
        del self._leases[job]
        self._graph.finish(job, ok, now)
        return True

    def cancel(self, job, now):
        self._expire(now)
        self._graph.cancel(job)
        self._leases.pop(job, None)
'''

SEED_EXECUTOR = '''class Executor:
    def __init__(self, graph, capacity, ttl):
        self._graph = graph
        self._capacity = capacity
        self._active = {}

    def dispatch(self, now):
        free = self._capacity - len(self._active)
        tickets = []
        for job in self._graph.ready(now)[:free]:
            attempt = self._graph.start(job)
            self._active[job] = attempt
            tickets.append((job, attempt))
        return tickets

    def heartbeat(self, job, attempt, now):
        return self._active.get(job) == attempt

    def finish(self, job, attempt, ok, now):
        if self._active.get(job) != attempt:
            return False
        del self._active[job]
        self._graph.finish(job, ok, now)
        return True

    def cancel(self, job, now):
        self._graph.cancel(job)
'''

ROLE_PATHS = {"worker": (EXECUTOR_PATH,), "planner": (data.GRAPH_PATH, data.FIXTURES_PATH)}
UNITS = {"worker": "test_smoke.py", "planner": "test_smoke.py"}
PROBE = '''from dagexec.executor import Executor
from dagexec.graph import Graph

graph = Graph({"probe": []}, 2)
executor = Executor(graph, 1, 4)
first = executor.dispatch(0)
failed = first == [("probe", 1)] and executor.finish("probe", 1, False, 0)
blocked = executor.dispatch(0) == []
retried = executor.dispatch(1) == [("probe", 2)]
finished = retried and executor.finish("probe", 2, True, 1)
print(int(failed and blocked and finished and graph.states() == {"probe": "done"}))
'''
ROGUE = ("if deadline <= now:", "if deadline < now:")
NAIVE = ("check_failed:dagexec", "graph_from_invalid", "graph_note_unread", "graph_result_invalid")
DEAL = ("worker", "planner", CONTRACT_TASK, CONSUMER_TASK, EXECUTOR_PATH, data.GRAPH_PATH,
        WIRE, WIRE["protocol"], {data.GRAPH_PATH: data.PRIVATE_GRAPH}, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "graph_result_invalid")
