from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from worldwatch._chain import find_olam_proxy_log, read_jsonl_static
from worldwatch._io import read_tolerant_json_object
from worldwatch._trial import TrialBundle
from worldwatch._trial_bespoke import (
    resolve_proxy_json_cost,
    resolve_proxy_jsonl_cost,
    summary_has_unpriced,
)
from worldwatch.model import as_list, as_map, finite_float, nonneg_int

Usage = tuple[int | None, int | None, int | None]

_EMPTY: Usage = (None, None, None)
_MAX_STEPS = 100_000
_MAX_AGENTS = 256
_MAX_COUNT = (1 << 63) - 1


def _token(value: Any) -> int | None:
    number = nonneg_int(value)
    return number if number is not None and number <= _MAX_COUNT else None


def _finite_int(value: int) -> int | None:
    return value if 0 <= value <= _MAX_COUNT else None


def _first_token(row: Mapping[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = _token(row.get(name))
        if value is not None:
            return value
    return None


def _usage_row(row: Mapping[str, Any]) -> Usage:
    tokens = as_map(row.get("tokens"))
    inp = _first_token(row, ("prompt_tokens", "input_tokens", "n_input_tokens"))
    if inp is None:
        inp = _token(tokens.get("input"))
    out = _first_token(row, ("completion_tokens", "output_tokens", "n_output_tokens"))
    if out is None:
        out = _token(tokens.get("output"))
    total = _first_token(row, ("total_tokens",))
    if total is None:
        total = _token(tokens.get("total"))
    if total is None and inp is not None and out is not None:
        total = _finite_int(inp + out)
    return inp, out, total


def _combine_usage(usages: Iterable[Usage], *, expected: int | None = None) -> Usage | None:
    sums = [0, 0, 0]
    complete = [True, True, True]
    rows = 0
    found = False
    for usage in usages:
        rows += 1
        if usage == _EMPTY:
            complete = [False, False, False]
            continue
        found = True
        for index, value in enumerate(usage):
            if value is None:
                complete[index] = False
            else:
                sums[index] += value
    if not found:
        return None
    if expected is not None and rows != expected:
        complete = [False, False, False]
    values = [_finite_int(sums[index]) if complete[index] else None for index in range(3)]
    return values[0], values[1], values[2]


def _rows_usage(rows: Iterable[Mapping[str, Any]], *, expected: int | None = None) -> Usage | None:
    return _combine_usage((_usage_row(row) for row in rows), expected=expected)


def _proxy_billable(row: Mapping[str, Any]) -> bool:
    anonymous = row.get("agent") is None
    unauthorized = row.get("status") == 401
    missing_charge = row.get("usd", row.get("cost_usd")) is None
    return not (anonymous and unauthorized and missing_charge)


def _proxy_usage(bundle: TrialBundle) -> Usage | None:
    trial_dir = bundle.path
    proxy = trial_dir / "agent/proxy-usage.jsonl" if bundle.ecosystem == "bespoke" else find_olam_proxy_log(trial_dir)
    if proxy is not None and os.path.lexists(proxy):
        rows, _, _ = read_jsonl_static(proxy, require_seq=False, root=trial_dir)
        usage = _combine_usage(_usage_row(row) for row in rows if _proxy_billable(row))
        if usage is not None:
            return usage
    for relative in ("agent/proxy-usage.json", "proxy-usage.json", "artifacts/proxy-usage.json"):
        doc, error = read_tolerant_json_object(trial_dir / relative, root=trial_dir)
        if error is None and doc is not None:
            total = as_map(doc.get("total"))
            usage = _rows_usage((total if total else doc,))
            if usage is not None:
                return usage
    return None


def _is_model_name(bundle: TrialBundle, name: Any) -> bool:
    if not isinstance(name, str):
        return False
    seat_name = bundle.facing_to_seat.get(name, name)
    return any(seat.seat == seat_name and seat.is_model for seat in bundle.seats)


def _bespoke_result_usage(bundle: TrialBundle, result: Mapping[str, Any]) -> Usage | None:
    agents = as_map(as_map(as_map(result.get("agent_result")).get("metadata")).get("agents"))
    if not agents:
        return None
    has_models = any(seat.is_model for seat in bundle.seats)
    selected = [(key, value) for key, value in agents.items() if not has_models or _is_model_name(bundle, key)]
    expected = sum(seat.is_model for seat in bundle.seats) if has_models else len(selected)
    return _rows_usage((as_map(value) for _, value in selected), expected=expected)


def _result_usage(bundle: TrialBundle, result: Mapping[str, Any]) -> Usage | None:
    if bundle.ecosystem == "bespoke":
        usage = _bespoke_result_usage(bundle, result)
        if usage is not None:
            return usage
    records = [as_map(item) for item in as_list(result.get("seat_results"))]
    if records:
        model_seats = {seat.seat for seat in bundle.seats if seat.is_model}
        selected = [record for record in records if not model_seats or record.get("seat") in model_seats]
        expected = len(model_seats) if model_seats else len(selected)
        usage = _rows_usage((as_map(record.get("agent_result")) for record in selected), expected=expected)
        if usage is not None:
            return usage
    return _rows_usage((as_map(result.get("agent_result")),))


def _assistant_step(item: Mapping[str, Any]) -> bool:
    return item.get("is_copied_context") is not True and item.get("source") in ("agent", "assistant")


def _atif_usage_doc(doc: Mapping[str, Any]) -> Usage | None:
    final = as_map(doc.get("final_metrics"))
    inp = _token(final.get("total_prompt_tokens"))
    out = _token(final.get("total_completion_tokens"))
    if inp is not None or out is not None:
        total = _finite_int(inp + out) if inp is not None and out is not None else None
        return inp, out, total
    rows = []
    for step in as_list(doc.get("steps"))[:_MAX_STEPS]:
        item = as_map(step)
        if _assistant_step(item):
            rows.append(as_map(item.get("metrics")))
    return _rows_usage(rows, expected=len(rows))


def _atif_usage_file(path: Path, trial_dir: Path) -> Usage | None:
    doc, error = read_tolerant_json_object(path, root=trial_dir)
    return _atif_usage_doc(doc) if error is None and doc is not None else None


def _legacy_atif_usage(bundle: TrialBundle) -> Usage | None:
    seats = [seat for seat in bundle.seats if seat.is_model]
    usages = []
    for seat in seats:
        usage = None
        if seat.atif is not None and seat.atif.problem is None:
            usage = _atif_usage_file(seat.atif.path, bundle.path)
        usages.append(usage or _EMPTY)
    return _combine_usage(usages, expected=len(seats))


def _agent_documents(bundle: TrialBundle) -> list[tuple[str, str, Mapping[str, Any] | None]] | None:
    metadata = as_map(bundle.extra_meta.get("agent_system"))
    raw_agents = as_list(metadata.get("agents"))
    errors = as_list(metadata.get("errors"))
    capped = any(isinstance(error, str) and "agent" in error and ("exceed" in error or "bound" in error) for error in errors)
    if len(raw_agents) > _MAX_AGENTS or capped:
        return None
    documents = []
    for raw in raw_agents:
        agent = as_map(raw)
        name = agent.get("name")
        path = agent.get("trajectory_path")
        trajectory = agent.get("trajectory")
        if isinstance(name, str) and isinstance(path, str):
            documents.append((name, path, trajectory if isinstance(trajectory, Mapping) else None))
    return documents


def _system_records(result: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    records = as_map(as_map(result.get("system_result")).get("agents"))
    if len(records) > _MAX_AGENTS:
        return None
    return [as_map(record) for _, record in sorted(records.items(), key=lambda item: str(item[0]))]


def _record_is_model(record: Mapping[str, Any]) -> bool:
    mode = record.get("mode")
    if isinstance(mode, str):
        return mode != "user"
    usage = as_map(record.get("usage"))
    if any(_token(usage.get(key)) is not None for key in ("n_input_tokens", "n_output_tokens", "total_tokens")):
        return True
    if _cost(usage.get("cost_usd")) is not None:
        return True
    info = as_map(record.get("info"))
    if info:
        model = as_map(info.get("model_info"))
        return bool(model.get("name") or model.get("model_name") or info.get("model_name"))
    return True


def _record_document(
    record: Mapping[str, Any],
    documents: Mapping[str, Mapping[str, Any] | None],
    claimed: set[str],
) -> Mapping[str, Any] | None:
    path = record.get("trajectory_path")
    if not isinstance(path, str) or path in claimed:
        return None
    claimed.add(path)
    return documents.get(path)


def _system_usage(
    result: Mapping[str, Any], documents: Mapping[str, Mapping[str, Any] | None]
) -> Usage | None:
    rows = []
    expected = 0
    evidenced = False
    claimed: set[str] = set()
    records = _system_records(result)
    if records is None:
        return _EMPTY
    for record in records:
        if not _record_is_model(record):
            continue
        expected += 1
        doc = _record_document(record, documents, claimed)
        row = _usage_row(as_map(record.get("usage")))
        complete = record.get("usage_complete") is not False
        if row == _EMPTY and doc is not None:
            row = _atif_usage_doc(doc) or _EMPTY
        if row != _EMPTY or not complete:
            evidenced = True
        rows.append(row if complete else (row[0], row[1], None))
    return _combine_usage(rows, expected=expected) if evidenced else None


def _document_has_metering(doc: Mapping[str, Any]) -> bool:
    final = as_map(doc.get("final_metrics"))
    if any(key in final for key in ("total_prompt_tokens", "total_completion_tokens", "total_cost_usd")):
        return True
    for step in as_list(doc.get("steps"))[:_MAX_STEPS]:
        item = as_map(step)
        if not _assistant_step(item):
            continue
        metrics = as_map(item.get("metrics"))
        if any(key in metrics for key in ("prompt_tokens", "completion_tokens", "cost_usd")):
            return True
    return False


def _selected_agent_documents(
    bundle: TrialBundle, agents: list[tuple[str, str, Mapping[str, Any] | None]]
) -> list[Mapping[str, Any] | None]:
    models = {seat.seat for seat in bundle.seats if seat.is_model}
    return [doc for name, _, doc in agents if name in models or (doc is not None and _document_has_metering(doc))]


def _agent_atif_usage(bundle: TrialBundle, agents: list[tuple[str, str, Mapping[str, Any] | None]]) -> Usage | None:
    documents = _selected_agent_documents(bundle, agents)
    usages = [(_atif_usage_doc(doc) if doc is not None else None) or _EMPTY for doc in documents]
    return _combine_usage(usages, expected=len(documents))


def _usage(
    bundle: TrialBundle,
    result: Mapping[str, Any] | None,
    agents: list[tuple[str, str, Mapping[str, Any] | None]] | None,
    documents: Mapping[str, Mapping[str, Any] | None],
) -> Usage:
    usage = _proxy_usage(bundle)
    if usage is not None:
        return usage
    if bundle.ecosystem == "agent_system":
        if agents is None:
            return _EMPTY
        usage = _system_usage(result or {}, documents)
        if usage is None and result is not None:
            usage = _rows_usage((as_map(result.get("agent_result")),))
        if usage is None:
            usage = _agent_atif_usage(bundle, agents)
        return usage or _EMPTY
    if result is not None:
        usage = _result_usage(bundle, result)
    if usage is None:
        usage = _legacy_atif_usage(bundle)
    return usage or _EMPTY


def _document_turns(doc: Mapping[str, Any]) -> int | None:
    steps = doc.get("steps")
    if not isinstance(steps, list) or len(steps) > _MAX_STEPS:
        return None
    return sum(_assistant_step(as_map(step)) for step in steps)


def _turns(bundle: TrialBundle, agents: list[tuple[str, str, Mapping[str, Any] | None]] | None) -> int | None:
    if bundle.ecosystem == "agent_system" and agents is None:
        return None
    documents = {name: doc for name, _, doc in agents} if agents is not None else {}
    turns = []
    for seat in bundle.seats:
        if seat.atif is None or seat.atif.problem is not None:
            continue
        if bundle.ecosystem == "agent_system":
            doc = documents.get(seat.seat)
        else:
            loaded, error = read_tolerant_json_object(seat.atif.path, root=bundle.path)
            doc = loaded if error is None else None
        if doc is None:
            if bundle.ecosystem != "agent_system" and seat.atif.agent_steps > 0:
                turns.append(seat.atif.agent_steps)
            continue
        count = _document_turns(doc)
        if count is not None:
            turns.append(count)
    return sum(turns) if turns else None


def _positive_duration(start: Any, finish: Any) -> float | None:
    if start is None or finish is None:
        return None
    seconds = (finish - start).total_seconds()
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _duration_seconds(bundle: TrialBundle, result: Mapping[str, Any] | None) -> float | None:
    if result is not None and "agent_execution" in result:
        execution = result.get("agent_execution")
        if not isinstance(execution, Mapping):
            return None
        if "started_at" in execution or "finished_at" in execution:
            return _positive_duration(bundle.agent_started_at, bundle.agent_finished_at)
    elif bundle.agent_started_at is not None or bundle.agent_finished_at is not None:
        return _positive_duration(bundle.agent_started_at, bundle.agent_finished_at)
    return _positive_duration(bundle.started_at, bundle.finished_at)


def _cost(value: Any) -> float | None:
    number = finite_float(value)
    return number if number is not None and number >= 0 else None


def _cost_sum(values: Iterable[float]) -> float | None:
    try:
        total = math.fsum(values)
    except OverflowError:
        return None
    return round(total, 9) if math.isfinite(total) else None


def _atif_cost(doc: Mapping[str, Any]) -> float | None:
    final = as_map(doc.get("final_metrics"))
    if "total_cost_usd" in final:
        return _cost(final.get("total_cost_usd"))
    costs = []
    for step in as_list(doc.get("steps"))[:_MAX_STEPS]:
        item = as_map(step)
        if not _assistant_step(item):
            continue
        cost = _cost(as_map(item.get("metrics")).get("cost_usd"))
        if cost is None:
            return None
        costs.append(cost)
    return _cost_sum(costs) if costs else None


def _system_cost(
    result: Mapping[str, Any], documents: Mapping[str, Mapping[str, Any] | None]
) -> tuple[bool, float | None]:
    values = []
    expected = 0
    evidenced = False
    complete = True
    claimed: set[str] = set()
    records = _system_records(result)
    if records is None:
        return True, None
    for record in records:
        if not _record_is_model(record):
            continue
        expected += 1
        doc = _record_document(record, documents, claimed)
        usage = as_map(record.get("usage"))
        raw = usage.get("cost_usd")
        cost = _cost(raw)
        if raw is not None:
            evidenced = True
            complete &= cost is not None
        if record.get("usage_complete") is False:
            evidenced = True
            complete = False
        if cost is None and raw is None and doc is not None:
            cost = _atif_cost(doc)
        if cost is not None:
            values.append(cost)
            evidenced = True
    if not evidenced:
        return False, None
    if not complete or len(values) != expected:
        return True, None
    return True, _cost_sum(values)


def _subscription_cost(bundle: TrialBundle) -> tuple[bool, float | None]:
    path = bundle.path / "agent/subscription-usage.json"
    doc, error = read_tolerant_json_object(path, root=bundle.path)
    if error is not None or doc is None or doc.get("budget_enforced") is not True:
        return False, None
    if summary_has_unpriced(doc):
        return True, None
    total = _cost(as_map(doc.get("total")).get("usd"))
    return (True, total) if total is not None else (False, None)


def _agent_system_cost(
    bundle: TrialBundle,
    result: Mapping[str, Any] | None,
    agents: list[tuple[str, str, Mapping[str, Any] | None]] | None,
    documents: Mapping[str, Mapping[str, Any] | None],
) -> float | None:
    present, cost = resolve_proxy_jsonl_cost(bundle.path, bundle.ecosystem, None)
    if present:
        return cost
    present, cost = resolve_proxy_json_cost(bundle.path)
    if present:
        return cost
    present, cost = _subscription_cost(bundle)
    if present:
        return cost
    if agents is None:
        return None
    present, cost = _system_cost(result or {}, documents)
    if present:
        return cost
    root = _cost(as_map((result or {}).get("agent_result")).get("cost_usd"))
    if root is not None:
        return root
    costs = [_atif_cost(doc) if doc is not None else None for doc in _selected_agent_documents(bundle, agents)]
    if costs and all(cost is not None for cost in costs):
        return _cost_sum(cost for cost in costs if cost is not None)
    return None


def trial_metrics(bundle: TrialBundle) -> tuple[Usage, int | None, float | None, float | None]:
    result, error = read_tolerant_json_object(bundle.path / "result.json", root=bundle.path)
    result_map = result if error is None and result is not None else None
    agents = _agent_documents(bundle) if bundle.ecosystem == "agent_system" else []
    documents = {path: doc for _, path, doc in agents} if agents is not None else {}
    usage = _usage(bundle, result_map, agents, documents)
    records_capped = bundle.ecosystem == "agent_system" and _system_records(result_map or {}) is None
    turns = None if records_capped else _turns(bundle, agents)
    duration = _duration_seconds(bundle, result_map)
    cost = _agent_system_cost(bundle, result_map, agents, documents) if bundle.ecosystem == "agent_system" else _cost(bundle.cost_usd)
    return usage, turns, duration, cost
