"""Whole tasks replayed offline from recorded model responses (D-129, docs/ci_replay_plan.md), and tests of
the replay itself on hand-written responses.

A failing recording means the host now does something else than when it was recorded. If that is intended,
run this file once with REPLAY_UPDATE=1: it rewrites what is expected, keeps the responses and calls no
model; review the diff. When the recorded answers no longer make sense, record again
(bench/record_replay.py, real model calls)."""

import copy
import json
import os
import time

import pytest

from bench import replay as rp

RECORDINGS = sorted(rp.RECORDINGS.glob('*.json'))


@pytest.mark.parametrize('path', RECORDINGS, ids=lambda p: p.stem)
async def test_recording(path):
    recording = rp.load(path)
    actual, problems = await rp.replay(recording)
    if os.environ.get('REPLAY_UPDATE') == '1' and problems:
        assert not any('model call' in p or 'not used' in p for p in problems), problems
        rp.save(path, {**recording, 'expected': actual})
        pytest.skip('expected part rewritten; review the diff')
    assert not problems, '\n'.join(problems[:20])


@pytest.mark.parametrize('path', RECORDINGS, ids=lambda p: p.stem)
def test_recordings_hold_nothing_private(path):
    assert rp.leaks(path.read_text(encoding='utf-8')) == []


# ---- the replay itself ----

def response(content=None, *calls):
    message = {'role': 'assistant', 'content': content}
    if calls:
        message['tool_calls'] = [{'id': i, 'type': 'function',
                                  'function': {'name': n, 'arguments': json.dumps(a)}} for i, n, a in calls]
    return {'id': 'r', 'object': 'chat.completion', 'created': 0, 'model': 'm',
            'choices': [{'index': 0, 'finish_reason': 'tool_calls' if calls else 'stop', 'message': message}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}}


SCENARIO = {'files': {'a.txt': 'one\ntwo\n'}, 'write': True, 'turns': [{'say': 'copy a.txt to b.txt'}]}
RESPONSES = [response(None, ('call_1', 'read_file', {'path': 'a.txt'})),
             response(None, ('call_2', 'write_file', {'path': 'b.txt', 'content': 'one\ntwo\n'})),
             response('Copied.')]


@pytest.fixture(scope='module')
async def _made():
    player = rp.Player(RESPONSES)
    return {'scenario': SCENARIO, 'responses': RESPONSES, 'expected': await rp.run_scenario(SCENARIO, player)}


@pytest.fixture
def made(_made):
    return copy.deepcopy(_made)


async def test_a_recording_replays_the_same_and_shows_what_happened(made):
    expected = made['expected']
    assert expected['results'][0]['status'] == 'completed' and expected['results'][0]['content'] == 'Copied.'
    assert expected['written'] == {'b.txt': 'one\ntwo\n'} and expected['deleted'] == []
    first, second, third = expected['requests']
    assert first['from'] is None and [m['role'] for m in first['messages']] == ['system', 'user']
    assert (second['from'], second['keep']) == (0, 2) and (third['from'], third['keep']) == (1, 4)
    assert second['messages'][1]['tool_call_id'] == 'call_1' and 'two' in second['messages'][1]['content']
    assert 'response_format' not in first['fields']            # D-128
    assert (await rp.replay(made))[1] == []


@pytest.mark.parametrize('change, where', [
    (lambda e: e['requests'][0]['fields'].update(response_format={'type': 'json_object'}), 'response_format'),
    (lambda e: e['requests'][1]['messages'][1].update(content='other'), 'requests[1].messages[1].content'),
    (lambda e: e['toolsets'][0].pop(), 'toolsets[0]'),
    (lambda e: e['requests'][0]['messages'][1]['context_fields'].pop(), 'context_fields'),
    (lambda e: e['written'].update({'b.txt': 'x'}), 'written'),
    (lambda e: e['results'][0].update(status='failed'), 'results[0].status'),
], ids=['field', 'tool result', 'tools', 'context', 'file', 'status'])
async def test_every_part_is_compared(made, change, where):
    change(made['expected'])
    problems = (await rp.replay(made))[1]
    assert problems and any(where in p for p in problems)


async def test_too_few_responses_fail_at_once(made):
    made['responses'].pop()
    started = time.monotonic()
    problems = (await rp.replay(made))[1]
    assert any('more model call' in p for p in problems)
    assert time.monotonic() - started < 6                      # no retry waits (about 15 seconds of them)


async def test_an_unused_response_is_a_problem(made):
    made['responses'].append(response('extra'))
    assert any('not used' in p for p in (await rp.replay(made))[1])


async def test_the_settings_come_back_and_do_not_leak_in(made, monkeypatch):
    from app.config import config
    monkeypatch.setattr(config, 'context_output_tokens', 77)
    monkeypatch.setattr(config, 'dashscope_api_key', 'mine')
    marked = set(config.model_fields_set)
    assert (await rp.replay(made))[1] == []
    assert (config.context_output_tokens, config.dashscope_api_key) == (77, 'mine')
    assert config.model_fields_set == marked


async def test_a_question_is_answered_in_the_next_turn():
    scenario = {'files': {}, 'turns': [{'say': 'pick one'}, {'say': 'red', 'answers': True}]}
    responses = [response(None, ('call_1', 'ask_user', {'question': 'Which colour?'})), response('red it is')]
    actual = await rp.run_scenario(scenario, rp.Player(responses))
    assert [r['status'] for r in actual['results']] == ['blocked', 'completed']
    assert 'red' in json.dumps(actual['requests'][1]['messages'])


async def test_the_recorder_reduces_and_renumbers():
    import httpx
    real = response('hi', ('provider-id', 'read_file', {'path': 'a'}))
    real['choices'][0]['message']['reasoning_content'] = 'secret thoughts'
    real['system_fingerprint'] = 'fp'
    seen = []

    def provider(request):
        seen.append(request)
        return httpx.Response(200, json=real) if len(seen) > 1 else httpx.Response(500, json={'error': {}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        recorder = rp.Recorder(client)
        request = httpx.Request('POST', 'https://x.test/v1/chat/completions', json={'messages': []},
                                headers={'authorization': 'Bearer k', 'user-agent': 'app'})
        assert (await recorder(request)).status_code == 500
        served = (await recorder(request)).json()
    assert recorder.failed == 1 and recorder.responses == [served] and len(recorder.requests) == 1
    assert served['choices'][0]['message']['tool_calls'][0]['id'] == 'call_1'
    text = json.dumps(served)
    assert 'secret' not in text and 'provider-id' not in text and 'fp' not in served
    assert seen[0].headers['authorization'] == 'Bearer k'


def test_run_specific_text_is_replaced(tmp_path):
    text = f'{tmp_path}\\a 0c59decf-175d-440e-8df2-5746c9a6b3db 2026-12-22T00:07:32.398094+00:00 2026-01-02 03:04:05'
    assert rp.normalized({'x': [text]}, tmp_path) == {'x': ['<work>\\a <uuid> <time> 2026-01-02 03:04:05']}
    nested = json.dumps(json.dumps(json.dumps(str(tmp_path / 'a'))))
    assert 'work>' in rp.normalized(nested, tmp_path) and tmp_path.name not in rp.normalized(nested, tmp_path)
    assert 'home folder' in rp.leaks(json.dumps(json.dumps('C:\\Users\\x\\y')), user='', home='/home/jo')


def test_windows_error_texts_do_not_depend_on_the_language():
    texts = [f"[WinError 2] {t}: 'a.py'" for t in ('系统找不到指定的文件。', 'The system cannot find the file specified')]
    assert {rp.normalized(t) for t in texts} == {"[WinError 2] <text>: 'a.py'"}


@pytest.mark.parametrize('text, kind', [
    ('a my-secret-value b', 'key'), ('sk-abcdefghijklmnop1234', 'key'), ('https://relay.test/v1', 'url'),
    (json.dumps('C:\\Users\\someone\\x'), 'home folder'), ('/home/jo/x', 'home folder'),
    ('written by jo.', 'user name'), ('mail a.b@example.org', 'e-mail')])
def test_private_data_is_named_but_not_shown(text, kind):
    found = rp.leaks(text, ('my-secret-value',), user='jo', home='/home/jo')
    assert kind in found and all(text not in f for f in found)


def test_ordinary_text_is_not_private():
    assert rp.leaks('def f(a): return a  # join, 12:30', ('k-1',), user='jo', home='/home/jo') == []


# ---- the recorder script ----

async def test_the_recorder_script_needs_confirmation(monkeypatch, capsys):
    from bench import record_replay
    monkeypatch.setattr(record_replay, 'record', None)         # calling it would fail
    assert await record_replay.main([]) == 0
    assert 'DRY RUN' in capsys.readouterr().out
    assert await record_replay.main(['nope']) == 2


def test_no_holdout_task_is_recorded():
    from bench import record_replay
    tasks = [s['task'] for s in record_replay.scenarios().values() if 'task' in s]
    assert tasks and all(rp.load(rp.TASKS / t / 'task.json')['split'] == 'tune' for t in tasks)


def test_a_run_that_missed_its_point_is_not_kept(made):
    from bench.record_replay import missing
    wants = {'status': ['completed'], 'tools': ['write_file']}
    assert missing(wants, made['expected'], made['responses']) == []
    assert missing({'status': ['blocked'], 'tools': ['delegate']}, made['expected'], made['responses']) == [
        "turn statuses ['completed']", 'delegate was not called']
