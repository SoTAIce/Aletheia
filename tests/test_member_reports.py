"""Long member reports keep their start and their end, and say what is missing (D-140,
docs/member_report_plan.md); no external services."""

import json
import re
from dataclasses import replace

import pytest

from app.agent.delegation import DELEGATE, DelegatingLoopRunner, DelegationOptions, ExploreOptions
from app.agent.model_view import OLD_OUTPUT_CHARS, shorten_output
from app.agent.step_models import AssistantMessage, SystemMessage, ToolCall, ToolMessage, UserMessage
from app.services.context_budget import ContextBudget
from app.services.request_fitter import RequestFitter
from test_delegation import SANDBOX, Scripted, _context, _registry, _sandbox_tools, delegate, reports, text
from test_loop_delegate import _messages, setup
from test_loop_delegate import call as explore_call
from test_sandbox_step3 import call

NOTE = re.compile(r'\[\.\.\. (\d+) characters omitted here by the host: the report was too long \.\.\.\]\n')
TEAM, EXPLORE = 4000, 3000


def long_report(chars):
    body = 'START of the report\n' + 'one line of copied source code\n' * (chars // 31 + 1)
    end = '\nCAVEAT: nothing was run'
    return body[:chars - len(end)] + end


def check_shown(shown, report, limit):
    """Both ends, the right count, never over the limit."""
    assert len(shown) <= limit
    assert shown.startswith('START of the report') and shown.endswith('CAVEAT: nothing was run')
    note = NOTE.search(shown)
    head, tail = shown[:note.start()], shown[note.end():]
    if not report.startswith(head):              # the host ended the last line itself
        head = head[:-1]
    assert report.startswith(head) and report.endswith(tail)
    assert int(note[1]) == len(report) - len(head) - len(tail) > 0


async def team_report(report):
    model = Scripted(delegate('d', tools=['read_file']), text(report), text('answer'))
    await DelegatingLoopRunner(model, _registry(*_sandbox_tools()), DelegationOptions()).run(_context())
    return reports(model)[0]


async def explore_report(report):
    runner, model, _, context = setup([explore_call('a', 'read_file', path='a.py'),
                                       explore_call('d', DELEGATE, task='find it'), text(report), text('done')])
    await runner.run(context)
    return json.loads(_messages(model, 3)[-1].content)


CASES = [(team_report, TEAM), (explore_report, EXPLORE)]


def test_the_limits():
    assert (DelegationOptions().report_chars, ExploreOptions().report_chars) == (TEAM, EXPLORE)


@pytest.mark.parametrize('run, limit', CASES, ids=['team', 'explore'])
async def test_a_report_within_the_limit_is_shown_as_it_is(run, limit):
    for chars in (200, limit - 1, limit):
        report = long_report(chars)
        assert len(report) == chars and (await run(report))['result'] == report


@pytest.mark.parametrize('run, limit', CASES, ids=['team', 'explore'])
async def test_a_longer_report_keeps_both_ends_and_says_how_much_is_missing(run, limit):
    for chars in (limit + 1, 9000):
        report = long_report(chars)
        check_shown((await run(report))['result'], report, limit)


async def test_a_report_in_one_long_line_is_cut_too():
    report = 'START of the report' + 'x' * 9000 + 'CAVEAT: nothing was run'
    check_shown((await team_report(report))['result'], report, TEAM)


async def test_the_reviewer_gets_both_ends_of_the_worker_report():
    report = long_report(9000)
    model = Scripted(delegate('d'), call('w', 'write_file', path='a.py'), call('r', 'run_tests'), text(report),
                     call('v', 'review', focus='check'),
                     call('decision', 'review_decision', decision='approve', problems=[]), text('reviewer'))
    output = await DelegatingLoopRunner(model, _registry(*_sandbox_tools()),
                                        replace(SANDBOX, review=True)).run(_context())
    seen = model.requests[5][0].content.split('\nLatest worker report:\n')[1]
    shown = seen[:seen.index('CAVEAT: nothing was run') + len('CAVEAT: nothing was run')]
    check_shown(shown, report, TEAM)
    assert output.content == report              # the user still gets all of it


async def test_an_automatic_answer_is_never_cut():
    report = long_report(9000)
    model = Scripted(delegate('d'), call('w', 'write_file', path='a.py'), call('r', 'run_tests'), text(report))
    output = await DelegatingLoopRunner(model, _registry(*_sandbox_tools()), SANDBOX).run(_context())
    assert output.content == report


async def test_the_other_fields_of_a_long_report_stay():
    report = long_report(9000)
    model = Scripted(delegate('d'), call('w', 'write_file', path='a.py'), call('r', 'run_tests'), text(report),
                     text('early'), text('again'))
    options = replace(SANDBOX, worker_tool_calls=2)
    tools = _sandbox_tools('exit code 1; 1.0s')
    with pytest.raises(Exception, match='rejected the answer twice'):
        await DelegatingLoopRunner(model, _registry(*tools), options).run(_context())
    shown = reports(model)[0]
    check_shown(shown.pop('result'), report, TEAM)
    assert 'used up its tool budget' in shown.pop('note')
    assert shown == {'member': 'worker-1', 'status': 'succeeded', 'files_written': ['a.py'],
                     'last_run': {'tool': 'run_tests', 'summary': 'exit code 1; 1.0s'},
                     'passing_run_after_last_write': False, 'delegations_remaining': 5}


# ---- older reports make room when the window is nearly full ----

def results(messages):
    return [json.loads(m.content)['result'] for m in messages if isinstance(m, ToolMessage)]


def history(count, report):
    messages = [SystemMessage('lead'), UserMessage('{"active_goal": "x"}')]
    for i in range(count):
        messages += [AssistantMessage(None, (ToolCall(f'c{i}', 'delegate', {'task': 'work'}),)),
                     ToolMessage(f'c{i}', json.dumps({'member': f'worker-{i + 1}', 'status': 'succeeded',
                                                      'result': report}, ensure_ascii=False))]
    return tuple(messages)


async def test_six_long_chinese_reports_fit_the_default_window():
    report = '开头' + '汉' * 9000 + '结论'
    turns = [turn for i in range(6) for turn in (delegate(f'd{i}', task='任务' * 150, tools=['read_file']), text(report))]
    model = Scripted(*turns, text('answer'))
    runner = DelegatingLoopRunner(model, _registry(*_sandbox_tools()), DelegationOptions())
    await runner.run(_context())
    request = model.requests[-1]
    assert [len(r) for r in results(request)] == [TEAM] * 6
    fitter = RequestFitter(ContextBudget(32768, 8192, 1024))
    receiver = Scripted(text('answer'))
    await fitter.generate(receiver, request, runner._lead_tools(), compact=True)
    sent = results(receiver.requests[0])
    assert sent[-2:] == results(request)[-2:]    # the latest two stay whole
    for old in sent[:-2]:
        assert len(old) <= 2 * OLD_OUTPUT_CHARS and 'older report shortened' in old
        assert old.startswith('开头') and old.endswith('结论')


def test_reports_stay_whole_while_there_is_room():
    messages = history(8, long_report(TEAM))
    assert RequestFitter(ContextBudget(32768, 8192, 1024)).compact(messages, ()) == messages


def test_the_first_tier_keeps_the_latest_six():
    messages = history(8, long_report(TEAM))
    needed = RequestFitter(ContextBudget(10 ** 6, 1, 0)).count_request(messages, ())
    fitter = RequestFitter(ContextBudget(int(needed / 0.7), 1, 0))       # between 60 % and 85 %
    sent = results(fitter.compact(messages, ()))
    assert [len(r) < TEAM for r in sent] == [True, True] + [False] * 6


def test_only_long_member_reports_are_shortened_and_only_once():
    def message(**payload):
        return ToolMessage('c', json.dumps(payload, ensure_ascii=False))
    short = message(member='worker-1', status='succeeded', result='x' * 2 * OLD_OUTPUT_CHARS)
    failed = message(member='worker-1', status='error', failure='TimeoutError')
    other = message(result='x' * 5000)
    for unchanged in (short, failed, other, ToolMessage('c', '["member", "result"]'), ToolMessage('c', 'HOST: no')):
        assert shorten_output(unchanged) is unchanged
    once = shorten_output(message(member='worker-1', status='succeeded', result=long_report(TEAM), note='n'))
    assert shorten_output(once) == once
    assert json.loads(once.content)['note'] == 'n'
