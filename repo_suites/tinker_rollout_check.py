from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, TypeGuard

from . import harbor_profile as profile
from . import rt_common, script_header_check

Row = dict[str, Any]
Finding = dict[str, str]
MAX_TIMEOUT = 86400
MAX_RUNS = 512
MAX_BYTES = 16 << 20
MAX_STEPS = 50000
PROVIDER = re.compile(
    r"https?://(?:[\w-]+\.)*(?:openai\.com|anthropic\.com|openrouter\.ai|openai\.azure\.com|"
    r"generativelanguage\.googleapis\.com|aiplatform\.googleapis\.com|api\.(?:groq|mistral|deepseek|"
    r"together|fireworks|x|perplexity|cohere|moonshot)\.(?:ai|com|xyz|cn)|api-inference\.huggingface\.co|"
    r"tinker\.thinkingmachines\.dev)\b|https?://(?!localhost[:/]|127\.0\.0\.1[:/]|relay[:/])"
    r"[\w.:-]+/v1/(?:chat/completions|completions|messages|responses)\b", re.I,
)
CREDENTIAL = re.compile(
    r'''(?ix)\b(?:[\w-]{0,64}[_-])?(?:api[_-]?key|auth[_-]?token|access[_-]?token|api[_-]?token|'''
    r'''(?:openai|anthropic|openrouter|tinker|hf|gemini|groq|huggingface)[_-](?:token|key))['"]?'''
    r'''(?:[ \t]*[:=][ \t]*|[ \t]+)['"]?([^\s,'";]+)|\bbearer[ \t]+([^\s,'";]+)''',
)
ENDPOINT = re.compile(
    r'''(?i)\b[\w-]{0,64}(?:base[_-]?url|api[_-]?(?:base|url|endpoint)|inference[_-]?url)['"]?'''
    r'''[ \t:=]+['"]?https?://(?!(?:localhost|127\.0\.0\.1|\[::1\]|relay)(?:[:/'"]|$)|\$)''',
)
HOST_ACCESS = re.compile(
    r'''(?ix)\b(?:privileged|host_network|network_host)['"]?\s*[:=]\s*['"]?(?:true|yes|1)\b'''
    r'''|\b(?:pid|ipc|network_mode|userns_mode|network)['"]?\s*[:=]\s*['"]?host\b'''
    r'''|--network[=\s]+host|docker\.sock|\b(?:cap_add|devices|bind_mounts)['"]?\s*[:=]'''
    r'''|(?:^|[\s\[,'"])(?:[.~$/])[^\s:'"]*:/|\btype\s*[:=]\s*['"]?bind\b''',
)
RESULTS = ('result.json', 'rollout.json', 'summary.json', 'verifier.json', 'verifier/result.json', 'verifier/details.json')
TRACES = ('agent/trajectory.json', 'trajectory.json', 'agent/trajectory.jsonl', 'trajectory.jsonl', 'events.jsonl')
REWARDS = ('reward.json', 'reward.txt', 'verifier/reward.json', 'verifier/reward.txt')
EXITS = ('exit_code.txt', 'verifier/exit_code.txt', 'verifier/exit_code', 'agent/exit_code.txt')
ARTIFACTS = frozenset(RESULTS + TRACES + REWARDS + EXITS)


def _number(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _bypass(text: str) -> bool:
    if PROVIDER.search(text) or ENDPOINT.search(text):
        return True
    for match in CREDENTIAL.finditer(text):
        value = match[1] or match[2]
        if not (re.fullmatch(r"\$(?:\w+|\{\w+\})", value) or value.startswith(('os.environ', 'os.getenv'))):
            return True
    return False


def _entrypoint(task: profile._Task) -> bool:
    verifier = profile._section(task.config, 'verifier')
    windows = str(profile._section(task.config, 'environment').get('os')).lower() == 'windows'
    name = 'test.bat' if windows else 'test.sh'
    for key in ('entrypoint', 'test_path'):
        if verifier.get(key, name) not in (name, f'tests/{name}', f'/tests/{name}', f'./tests/{name}'):
            return False
    data = task.files.get(f'tests/{name}')
    if not data or b'\x00' in data:
        return False
    if windows:
        return bool(data.strip())
    header = data[:script_header_check.LINUX_HEADER_BYTES]
    return (script_header_check._finding(header, None) is None and re.match(rb'#![ \t]*/\S+', header) is not None
            and any(line.strip() and not line.lstrip().startswith(b'#') for line in data.splitlines()))


def _isolated(task: profile._Task) -> bool:
    env = profile._section(task.config, 'environment')
    if env.get('allow_internet', False) is not False:
        return False
    separate = profile._section(task.config, 'verifier').get('environment')
    if separate is not None and (not isinstance(separate, dict) or separate.get('allow_internet', False) is not False
                                 or separate.get('network_mode') not in profile.OFFLINE_MODES
                                 or not (separate.get('network_mode') or separate.get('allow_internet') is False)):
        return False
    user = profile._section(task.config, 'agent').get('user')
    if user is not None:
        return str(user).lower() not in profile.ROOT_USERS
    for keyword, rest in reversed(profile._instructions(task, 'environment/Dockerfile')):
        if keyword == 'FROM':
            break
        if keyword == 'USER':
            return bool(rest) and rest.lower().split()[0] not in profile.ROOT_USERS
    return True


def _task(directory: Path, label: str, findings: list[Finding]) -> None:
    task = profile._snapshot(directory)

    def flag(check: str, detail: str, path: str = 'task.toml') -> None:
        findings.append(dict(path=f'{label}/{path}', check=check, detail=detail))

    if task.config_error:
        flag('task_config', task.config_error)
    agents = task.config.get('agents', {})
    if not isinstance(agents, dict) or len(agents) > 64:
        flag('task_config', 'expected a table of at most 64 agents')
        agents = {}
    default = profile._section(task.config, 'agent').get('timeout_sec')
    roles = [('agent', task.config.get('agent')), ('verifier', task.config.get('verifier'))]
    for role, section in [*roles, *(('seat', seat) for seat in agents.values())]:
        timeout = section.get('timeout_sec', default if role == 'seat' else None) if isinstance(section, dict) else None
        if not _number(timeout) or not 0 < timeout <= MAX_TIMEOUT:
            flag(f'{role}_timeout', f'{role}.timeout_sec must be in (0, {MAX_TIMEOUT}]')
        if isinstance(section, dict) and (section.get('allow_internet', False) is not False
                                         or role == 'seat' and section.get('network_mode') not in profile.OFFLINE_MODES):
            flag('container_isolation', f'{role} permits external network access')
    if not _isolated(task):
        flag('container_isolation', 'unsafe network policy or explicit root agent')
    if not _entrypoint(task):
        flag('verifier_entrypoint', 'missing or invalid tests/test.sh (test.bat on Windows)', 'tests')
    env = profile._section(task.config, 'environment')
    image = env.get('docker_image')
    dockerfile = task.files.get('environment/Dockerfile') or b''
    compose = profile._files(task, 'environment/', profile.COMPOSE_RE)
    if not (isinstance(image, str) and image.strip() or re.search(rb'(?im)^\s*FROM\s+\S+', dockerfile)
            or any(task.files[path] for path in compose)):
        flag('container_isolation', 'no container image, Dockerfile or Compose definition')
    if task.links:
        flag('container_isolation', 'linked task inputs cannot be checked', min(task.links))
    checks = [profile._check_network, profile._check_verifier, profile._check_exposure, profile._check_secrets]
    if not task.links:
        checks.append(profile._check_privileged)
    for check in checks:
        for row in check(task):
            code = 'relay_bypass' if row['check'] == 'hardcoded_secrets' else 'container_isolation'
            flag(code, row['check'], row['path'])
    for rel, data in sorted(task.files.items()):
        if data is None:
            flag('task_input', 'file exceeds the task scan limit', rel)
            continue
        text = json.dumps(task.config, default=str) if rel == 'task.toml' else data.decode('utf-8', 'replace')
        if _bypass(text):
            flag('relay_bypass', 'direct inference endpoint or credential literal', rel)
        if (rel == 'task.toml' or rel in compose or profile.DOCKERFILE_RE.fullmatch(Path(rel).name)) and HOST_ACCESS.search(text):
            flag('container_isolation', 'container grants host access', rel)


class Invalid(ValueError):
    pass


def _require(valid: bool, check: str, detail: str) -> None:
    if not valid:
        raise Invalid(check, detail)


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    row = dict(pairs)
    _require(len(row) == len(pairs), 'artifact', 'duplicate JSON key')
    return row


def _read(path: Path) -> str:
    _require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_BYTES,
             'artifact', 'expected a nonempty regular file within the scan limit')
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    _require(len(raw) <= MAX_BYTES, 'artifact', 'file exceeds the scan limit')
    return raw.decode('utf-8')


def _runs(root: Path) -> dict[Path, set[str]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError('invalid runs directory')
    found: dict[Path, set[str]] = {}

    def visit(entry: os.DirEntry[str]) -> bool:
        path = Path(entry.path)
        if entry.is_symlink():
            raise ValueError('linked input in runs directory')
        if entry.is_dir(follow_symlinks=False):
            return entry.name != '.git'
        parent = path.parent
        if parent != root and parent.name in ('agent', 'verifier'):
            parent = parent.parent
        rel = path.relative_to(parent).as_posix()
        if rel in ARTIFACTS:
            found.setdefault(parent, set()).add(rel)
            if len(found) > MAX_RUNS:
                raise ValueError('too many run directories')
        return False

    profile._walk(root, visit)
    return found


def _reward(value: Any) -> float:
    _require(_number(value) and 0 <= value <= 1, 'reward', 'expected one finite number in [0, 1]')
    return float(value)


def _timing(row: Row) -> bool:
    if 'started_at' not in row and 'finished_at' not in row:
        return False
    start, end = row.get('started_at'), row.get('finished_at')
    valid = False
    if isinstance(start, str) and isinstance(end, str):
        try:
            valid = datetime.fromisoformat(start) <= datetime.fromisoformat(end)
        except (ValueError, TypeError):
            valid = False
    elif _number(start) and _number(end):
        valid = start <= end
    _require(valid, 'trajectory', 'missing, malformed or reversed episode timestamps')
    return True


def _execution(row: Row) -> None:
    _require(row.get('exception_info') is None and not row.get('error') and not row.get('verifier_error'),
             'execution', 'trial or verifier reported an error')
    for key in ('timed_out', 'timeout', 'agent_timed_out', 'verifier_timed_out', 'agent_timeout',
                'verifier_timeout', 'truncated', 'cancelled'):
        _require(row.get(key, False) is False, 'timeout', 'timeout, cancellation or incomplete episode')
    for key in ('status', 'state', 'finish_reason', 'stop_reason', 'termination_reason', 'exception_type'):
        status = str(row.get(key, '')).lower()
        _require('timeout' not in status and status not in ('timed_out', 'failed', 'error', 'cancelled', 'canceled',
                 'running', 'incomplete', 'truncated', 'max_tokens', 'length'), 'execution', 'incomplete execution')


def _outcome(row: Row, rewards: list[float], exits: list[int]) -> None:
    _execution(row)
    _require(row.get('reward_valid', True) is True, 'reward', 'explicitly invalid reward')
    for key in ('exit_code', 'returncode', 'return_code', 'agent_exit_code', 'verifier_exit_code'):
        if key in row:
            code = row[key]
            _require(type(code) is int and code in (0, 1), 'exit_code', 'invalid, timed out or abnormal process exit')
            exits.append(code)
    if 'reward' in row:
        rewards.append(_reward(row['reward']))
    if 'rewards' in row:
        values = row['rewards']
        _require(isinstance(values, dict) and set(values) == {'reward'}, 'reward', 'expected a single reward field')
        rewards.append(_reward(values['reward']))


def _records(result: Row) -> list[Row]:
    records = [result]
    seats = result.get('seats', {})
    if isinstance(seats, dict):
        records.extend(seats.values())
    for key in ('step_results', 'seat_results'):
        extra = result.get(key)
        if extra is not None:
            _require(isinstance(extra, list) and len(extra) <= MAX_STEPS, 'execution', 'invalid outcome list')
            records.extend(extra)
    for index in range(len(records)):
        parent = records[index]
        _require(isinstance(parent, dict), 'execution', 'invalid process outcome')
        for key in ('agent_result', 'agent_execution', 'verifier_result', 'verifier', 'agent'):
            child = parent.get(key)
            if key == 'verifier_result' and key in parent:
                _require(isinstance(child, dict) and ('reward' in child or 'rewards' in child),
                         'reward', 'missing verifier reward')
            if isinstance(child, dict):
                records.append(child)
    return records


def _identity(row: Row, ids: dict[str, str]) -> None:
    for key in ('episode_id', 'rollout_id'):
        if key in row:
            value = row[key]
            _require(isinstance(value, str) and bool(value.strip()) and ids.setdefault(key, value) == value,
                     'trajectory', 'invalid or mixed episode identities')


def _boundary(row: Row, ids: dict[str, str]) -> bool:
    _identity(row, ids)
    closed = _timing(row) or row.get('status') == 'completed'
    for key in ('done', 'terminal', 'completed', 'terminated', 'closed'):
        if key in row:
            _require(row[key] is True, 'trajectory', 'episode is not complete')
            closed = True
    return closed


def _action(step: Row, role: Any) -> bool:
    if step.get('is_copied_context') or step.get('llm_call_count') == 0:
        return False
    if step.get('action') or step.get('seat'):
        return True
    if role not in ('agent', 'assistant'):
        return False
    calls = step.get('tool_calls')
    if calls:
        obs = step.get('observation')
        if not isinstance(calls, list) or not isinstance(obs, dict) or not isinstance(obs.get('results'), list):
            raise Invalid('trajectory', 'missing tool observation')
        requested = [call.get('tool_call_id') for call in calls if isinstance(call, dict)]
        observed = [result.get('source_call_id') for result in obs['results'] if isinstance(result, dict)]
        _require(len(requested) == len(calls) and len(observed) == len(obs['results'])
                 and all(isinstance(key, str) and key for keys in (requested, observed) for key in keys)
                 and len(set(requested)) == len(calls) and set(requested) == set(observed),
                 'trajectory', 'unmatched tool calls')
        return True
    text = step.get('message', step.get('content'))
    return bool(text.strip()) if isinstance(text, str) else isinstance(text, list) and bool(text)


def _trace(trace: Row, closed: bool, ids: dict[str, str], rewards: list[float], exits: list[int]) -> None:
    steps = trace.get('steps')
    if not isinstance(steps, list) or not 2 <= len(steps) <= MAX_STEPS:
        raise Invalid('trajectory', 'missing or invalid episode steps')
    metrics = trace.get('final_metrics')
    if isinstance(metrics, dict) and 'total_steps' in metrics:
        _require(metrics['total_steps'] == len(steps), 'trajectory', 'step count mismatch')
        closed = True
    _require(not trace.get('continued_trajectory_ref'), 'trajectory', 'trajectory is a continuation')
    acted = False
    previous = rt_common.GENESIS
    chained = isinstance(steps[0], dict) and 'entry_hash' in steps[0]
    numbered = isinstance(steps[0], dict) and 'step_id' in steps[0]
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise Invalid('trajectory', 'expected a step object')
        number = step.get('step_id', i)
        _require(('step_id' in step) == numbered and type(number) is int and number == i,
                 'trajectory', 'step IDs must start at 1 without gaps')
        _require(('entry_hash' in step) == chained, 'trajectory', 'mixed event formats')
        if chained:
            _require(rt_common.check_row(step, i, previous), 'trajectory', 'broken event chain')
            previous = step['entry_hash']
        _identity(step, ids)
        role = step.get('source', step.get('role'))
        kind = step.get('kind', step.get('type', step.get('event')))
        start = kind in ('episode_start', 'episode_started', 'world_started', 'start')
        end = kind in ('episode_end', 'episode_finished', 'world_closed', 'end', 'terminal')
        if 'is_first' in step:
            _require(step['is_first'] is (i == 1), 'trajectory', 'misplaced initial flag')
        _require(not start or i == 1, 'trajectory', 'interior episode start')
        if i == 1:
            _require(start or role in ('system', 'user') or step.get('is_first') is True,
                     'trajectory', 'missing initial prompt or start marker')
        for key in ('done', 'terminal', 'terminated', 'is_last'):
            if key in step:
                _require(step[key] is (i == len(steps)), 'trajectory', 'misplaced terminal flag')
                end |= step[key]
        _require(not end or i == len(steps), 'trajectory', 'prematurely terminated episode')
        if end:
            _outcome(step, rewards, exits)
        else:
            _execution(step)
        action = _action(step, role)
        acted |= action
        if i == len(steps):
            _require(end or (closed and action and not chained), 'trajectory', 'missing terminal episode boundary')
    _require(acted, 'trajectory', 'no policy action between episode boundaries')


def _trial(directory: Path, files: set[str]) -> bool:
    rewards: list[float] = []
    exits: list[int] = []
    ids: dict[str, str] = {}
    traces: list[Any] = []
    closed = False
    for name in sorted(files):
        raw = _read(directory / name)
        if name in EXITS:
            _outcome({'exit_code': int(raw)}, rewards, exits)
        elif name in REWARDS:
            value = float(raw) if name.endswith('.txt') else json.loads(raw, object_pairs_hook=_unique)
            if isinstance(value, dict):
                _require(set(value) == {'reward'}, 'reward', 'expected one scalar reward')
                value = value['reward']
            rewards.append(_reward(value))
        elif name in TRACES:
            if name.endswith('.jsonl'):
                rows = raw.splitlines()
                _require(len(rows) <= MAX_STEPS, 'trajectory', 'too many trajectory steps')
                traces.append([json.loads(line, object_pairs_hook=_unique) for line in rows])
            else:
                traces.append(json.loads(raw, object_pairs_hook=_unique))
        else:
            result = json.loads(raw, object_pairs_hook=_unique)
            _require(isinstance(result, dict), 'artifact', 'expected a trial result object')
            if files == {'result.json'} and 'stats' in result and 'n_total_trials' in result:
                return False
            for row in _records(result):
                _identity(row, ids)
                _outcome(row, rewards, exits)
            if name in ('result.json', 'summary.json', 'rollout.json'):
                closed |= _boundary(result, ids)
                if 'trajectory' in result or 'steps' in result:
                    traces.append(result.get('trajectory', result))
    _require(bool(rewards), 'reward', 'missing reward evidence')
    _require(len(traces) == 1, 'trajectory', 'expected exactly one episode trajectory')
    trace = traces[0]
    if isinstance(trace, list):
        trace = {'steps': trace}
    _require(isinstance(trace, dict), 'trajectory', 'expected a trajectory object')
    _outcome(trace, rewards, exits)
    closed |= _boundary(trace, ids)
    _trace(trace, closed, ids, rewards, exits)
    _require(len(set(rewards)) == 1, 'reward', 'conflicting reward evidence')
    _require(not rewards[0] or not any(exits), 'exit_code', 'positive reward despite unsuccessful exit')
    return True


def _report(suite: Path | None, runs: Path | None) -> Row:
    findings: list[Finding] = []
    tasks = profile._task_dirs(suite) if suite is not None else []
    if suite is not None:
        for task in tasks:
            label = (Path('suite') / task.relative_to(suite)).as_posix()
            try:
                _task(task, label, findings)
            except (ValueError, RecursionError, OverflowError):
                findings.append(dict(path=label, check='task_input', detail='invalid or excessive task data'))
    count = 0
    if runs is not None:
        for directory, files in sorted(_runs(runs).items()):
            label = (Path('runs') / directory.relative_to(runs)).as_posix()
            try:
                if not _trial(directory, files):
                    continue
            except Invalid as exc:
                findings.append(dict(path=label, check=exc.args[0], detail=exc.args[1]))
            except (ValueError, RecursionError, OverflowError):
                findings.append(dict(path=label, check='artifact', detail='malformed rollout or verifier data'))
            count += 1
        if not count:
            raise ValueError('no rollout artifacts found')
    assert tasks or count
    return dict(schema=1, ok=not findings, task_count=len(tasks), run_count=count,
                total_findings=len(findings), findings=findings)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m repo_suites tinker-rollout-check', allow_abbrev=False,
        description='Offline Harbor + Tinker preflight. Supply one directory or both. '
                    'Exit 0: clean, 1: findings, 2: usage or input error.',
        epilog=f'Tasks need offline isolation and timeouts in (0, {MAX_TIMEOUT}] seconds. '
               'Rollouts need one reward in [0, 1] consistent with verifier files and process exits. '
               'Provide an initial prompt, a policy action and a completed trial or explicit terminal marker.',
    )
    parser.add_argument('--suite-dir', type=Path, help='Harbor task or suite with task.toml and tests/test.sh')
    parser.add_argument('--runs-dir', type=Path, help='Trial or job with result.json, agent/trajectory.json and optional verifier files')
    parser.add_argument('--json', action='store_true', help='emit canonical JSON instead of text')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.suite_dir is None and args.runs_dir is None:
            parser.error('provide --suite-dir, --runs-dir or both')
        report = _report(args.suite_dir, args.runs_dir)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    except (OSError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    if args.json:
        print(rt_common.canon(report))
    else:
        print(f"{'PASS' if report['ok'] else 'FAIL'} tasks={report['task_count']} runs={report['run_count']} findings={report['total_findings']}")
        for row in report['findings']:
            print(f"{row['path']}: {row['check']}: {row['detail']}")
    return int(not report['ok'])


def run_dst(root: Path) -> None:
    from ._run_inputs import capture

    root.mkdir(parents=True, exist_ok=True)
    rng = Random(20261222)
    with TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        suite, trial = base / 'suite', base / 'job' / 'example__trial'
        task = suite / 'example'
        config = ('artifacts = ["/tmp/answer"]\n[environment]\nnetwork_mode = "no-network"\n[verifier]\ntimeout_sec = 60\n'
                  'environment_mode = "separate"\n[agent]\ntimeout_sec = 300\n[agent.env]\nOPENAI_BASE_URL = "${RELAY_URL}"\n')
        profile._write_task(task, {'task.toml': config, 'instruction.md': 'Write 42 to /tmp/answer.',
            'environment/Dockerfile': 'FROM alpine:3.20\nUSER nobody\n',
            'tests/test.sh': '#!/bin/sh\ntest "$(cat /tmp/answer)" = 42 && r=1 || r=0\necho "$r" > /logs/verifier/reward.txt\n'})
        result: Row = dict(started_at='2026-01-01T00:00:00Z', finished_at='2026-01-01T00:00:10Z',
                           verifier_result=dict(rewards=dict(reward=1.0), exit_code=0))
        trace = dict(steps=[dict(step_id=1, source='user', message='Write 42'), dict(step_id=2, source='agent', message='Done')])
        profile._write_task(trial, {'result.json': rt_common.canon(result), 'agent/trajectory.json': rt_common.canon(trace),
                                     'verifier/reward.txt': '1\n'})
        argv = ['--suite-dir', str(suite), '--runs-dir', str(trial.parent), '--json']
        clean = capture(lambda: main(argv))
        assert clean == capture(lambda: main(argv)) and clean[0] == 0 and not clean[2], clean
        report = json.loads(clean[1])
        assert report['ok'] and report['task_count'] == report['run_count'] == 1 and not report['findings']
        faults = [
            (task / 'task.toml', config.replace('${RELAY_URL}', 'https://api.openai.com/v1'), 'relay_bypass'),
            (task / 'task.toml', config + 'OPENAI_API_KEY = "synthetic-private"\n', 'relay_bypass'),
            (task / 'task.toml', config.replace('300', 'inf'), 'agent_timeout'),
            (task / 'task.toml', config.replace('60', '0'), 'verifier_timeout'),
            (task / 'task.toml', config.replace('no-network', 'public'), 'container_isolation'),
            (task / 'tests/test.sh', '#!/bin/sh\n', 'verifier_entrypoint'),
            (trial / 'verifier/reward.txt', 'NaN', 'reward'),
            (trial / 'verifier/reward.txt', '1.01', 'reward'),
            (trial / 'verifier/reward.txt', '-0.5', 'reward'),
            (trial / 'result.json', rt_common.canon(dict(result, reward=True)), 'reward'),
            (trial / 'result.json', rt_common.canon(dict(result, verifier_exit_code=124)), 'exit_code'),
            (trial / 'verifier/reward.txt', '0.5', 'reward'),
            (trial / 'result.json', rt_common.canon(dict(result, timed_out=True)), 'timeout'),
            (trial / 'result.json', rt_common.canon(dict(result, exit_code=1)), 'exit_code'),
            (trial / 'result.json', rt_common.canon(dict(result, verifier_result=None)), 'reward'),
            (trial / 'agent/trajectory.json', rt_common.canon(dict(trace, done=False)), 'trajectory'),
            (trial / 'agent/trajectory.json', rt_common.canon(dict(trace, steps=trace['steps'][:1])), 'trajectory'),
            (trial / 'agent/trajectory.json', rt_common.canon(dict(trace, steps=trace['steps'][::-1])), 'trajectory'),
        ]
        rng.shuffle(faults)
        for path, replacement, check in faults:
            original = path.read_bytes()
            path.write_text(replacement, encoding='utf-8')
            code, out, err = capture(lambda: main(argv))
            assert code == 1 and not err and 'synthetic-private' not in out, (check, code)
            assert check in {item['check'] for item in json.loads(out)['findings']}, (check, out)
            path.write_bytes(original)
        assert capture(lambda: main(argv)) == clean
        for reward in (0, 0.25, 1):
            result['verifier_result']['rewards']['reward'] = reward
            profile._write_task(trial, {'result.json': rt_common.canon(result), 'verifier/reward.txt': str(reward)})
            assert capture(lambda: main(argv)) == clean
        assert capture(lambda: main([]))[0] == 2


if __name__ == '__main__':
    raise SystemExit(main())
