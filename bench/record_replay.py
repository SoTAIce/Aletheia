"""Record replay scenarios with a real model (D-129, docs/ci_replay_plan.md section 4.6).

    python -m bench.record_replay                         print the plan, no model calls
    python -m bench.record_replay --confirm-live NAME...  record (real calls, need the user's authorization)

Uses the DashScope endpoint and key of the settings, never the separate endpoint. A recording is saved only
when the task ended as the scenario wants, it replays without a difference, and no private data is found in
it: the repository is public. Read a new recording before committing it.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from bench import replay as rp

MODEL = 'qwen3.8-flash'


def _goal(task: str, key: str = 'goal') -> str:
    return rp.load(rp.TASKS / task / 'task.json')[key]


def scenarios() -> dict[str, dict]:
    """Tune tasks and one made-up task only; the holdout tasks are never recorded (D-035). 'wants' is what
    the run must show for the recording to be worth keeping: the status of each turn and tools called."""
    return {
        'read_only_qa': {'task': 'log_errors_qa', 'turns': [{'say': _goal('log_errors_qa')}],
                         'wants': {'status': ['completed'], 'tools': []}},
        'write_file': {'task': 'merge_intervals', 'write': True,
                       'turns': [{'say': _goal('merge_intervals', 'write_goal')}],
                       'wants': {'status': ['completed'], 'tools': ['write_file']}},
        'ask_and_resume': {
            'files': {'notes.txt': '周一：仓库盘点，发现缺少 12 箱螺丝。\n周二：补货到仓，盘点差异清零。\n'},
            'turns': [{'say': '读取根目录下的 notes.txt，写一句话的摘要。摘要用中文还是英文我还没说，'
                              '先用 ask_user 问我，得到回答后再写。'},
                      {'say': '用英文。', 'answers': True}],
            'wants': {'status': ['blocked', 'completed'], 'tools': ['ask_user']}},
        'two_turns': {'task': 'config_merge_qa',
                      'turns': [{'say': _goal('config_merge_qa')},
                                {'say': '你刚才给出的 server_workers 是多少？用一句话回答，不用再读文件。'}],
                      'wants': {'status': ['completed', 'completed'], 'tools': []}},
        'team_delivery': {'task': 'parse_duration', 'write': True, 'mode': 'team',
                          'turns': [{'say': _goal('parse_duration', 'write_goal')}],
                          'wants': {'status': ['completed'], 'tools': ['delegate', 'write_file']}},
    }


def missing(wants: dict, expected: dict, responses: list) -> list[str]:
    """What the scenario wanted and the run did not show."""
    statuses = [r['status'] for r in expected['results']]
    called = {c['function']['name'] for r in responses for choice in r['choices']
              for c in choice['message'].get('tool_calls') or []}
    problems = [f'turn statuses {statuses}'] if statuses != wants['status'] else []
    return problems + [f'{tool} was not called' for tool in wants['tools'] if tool not in called]


async def record(name: str, scenario: dict, base_url: str, api_key: str) -> tuple[dict | None, list[str]]:
    """One real run. Returns the recording, or None with the reasons it is not kept (kinds, never content)."""
    import httpx
    scenario = dict(scenario, model={'rag_model': MODEL, 'rag_enable_thinking': False,
                                     'rag_model_timeout_seconds': 120.0})
    wants = scenario.pop('wants')
    async with httpx.AsyncClient(timeout=120) as client:
        recorder = rp.Recorder(client)
        expected = await rp.run_scenario(scenario, recorder, base_url=base_url, api_key=api_key)
    problems = missing(wants, expected, recorder.responses)
    if recorder.failed:
        problems.append(f'{recorder.failed} failed model call(s)')
    recording = {'recorded_with': MODEL, 'scenario': scenario, 'responses': recorder.responses,
                 'expected': expected}
    problems += [f'private data: {kind}' for kind in rp.leaks(rp.dump(recording), (api_key, base_url))]
    if not problems:
        problems += (await rp.replay(recording))[1][:5]
    return (None, problems) if problems else (recording, [])


async def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Record replay scenarios (see docs/ci_replay_plan.md)')
    parser.add_argument('names', nargs='*', help='scenarios; default all')
    parser.add_argument('--confirm-live', action='store_true', help='required: calls the real model provider')
    args = parser.parse_args(argv)
    known = scenarios()
    names = args.names or list(known)
    if unknown := [n for n in names if n not in known]:
        print('unknown scenario:', ', '.join(unknown), '; known:', ', '.join(known), file=sys.stderr)
        return 2
    if not args.confirm_live:
        print(f'DRY RUN (no model calls). Add --confirm-live to run {len(names)} task(s) on {MODEL}: '
              + ', '.join(names))
        return 0
    from app.config import config
    if not config.dashscope_api_key:
        print('DASHSCOPE_API_KEY is empty', file=sys.stderr)
        return 2
    failed = 0
    for name in names:
        try:
            recording, problems = await record(name, known[name], config.dashscope_base_url,
                                               config.dashscope_api_key)
        except Exception as exc:
            recording, problems = None, [type(exc).__name__]      # type name only (D-033)
        if recording is None:
            failed += 1
            print(f'{name}: NOT saved: ' + '; '.join(problems))
            continue
        rp.save(rp.RECORDINGS / f'{name}.json', recording)
        print(f'{name}: saved, {len(recording["responses"])} model calls, '
              f'{sum(r["usage"]["total_tokens"] or 0 for r in recording["responses"])} tokens')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
