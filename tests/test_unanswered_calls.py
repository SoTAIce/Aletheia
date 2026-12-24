"""A call that needs the user's confirmation when no one can answer (D-147, docs/unanswered_calls_plan.md):
the model is told once and for all, the loop stops trying after three such rounds, and the user is told.
All offline: scripted models, fake tools."""

import asyncio
from types import SimpleNamespace

import pytest

from loop_fakes import loop_reply
from test_injection_taint import (
    FailingTool, FakeAsker, FakeTool, by_name, calls, run_tools, search_call, search_tool, service,
    tool_message_texts, tools,   # noqa: F401 (tools is a fixture)
)
from test_schedule_state import DAY, _process, _task
from test_schedules import _MeteredModel

from app.agent.agent_loop import AgentLoopRunner, HostTool, HostToolResult, LoopOptions
from app.agent.hooks import HookSet, HookedTool, using_hooks
from app.agent.notices import NOTICES, answer_notices
from app.agent.permission_rules import PermissionRules, RuleGate, parse_permission_rules
from app.agent.run_limits import RunLimits
from app.agent.step_models import ModelTurn, ToolDefinition, ToolsShownOnly
from app.agent.terminal_input import TerminalAsker, TerminalReader
from app.agent.tool_trust import TaintState
from app.agent.trace_view import build_trace, render_text
from app.api.approvals import DenyAsker, WebAsker
from app.api.runs import Run as WebRun
from app.models.taskstate import TaskStatus
from app.services.rag_agent_service import _history_usage
from tests.test_answer_flags import Run, call, team
from tests.test_output_limit import codes, reply

NOTE = ('No one can answer in this task, so a call that needs confirmation will be refused again however it is '
        'worded. Do not retry it. Continue with what you already have, and say in your answer what is missing.')
UNANSWERED = '注意：有调用要你确认才能执行，但当时没有人可以回答，都被拒绝了，回答可能因此缺内容。可以在权限规则文件里允许需要的工具。'
REFUSED = '注意：这次任务反复尝试没有人可以确认的调用，宿主让它提前收尾，最后的回答可能没有做完。'
ASK_SEARCH = {'rule': [{'tool': 'search_web', 'action': 'ask'}]}
DONE = ModelTurn('done')


def ended_terminal(lines=None, prompts=None):
    """A terminal whose input has ended, as with `< NUL` on Windows (isatty() is still True there)."""
    def read(prompt):
        (prompts if prompts is not None else []).append(prompt)
        raise EOFError
    write = (lines if lines is not None else []).append
    return TerminalAsker(TerminalReader(read_fn=read, write=write), wait_seconds=5, write=write)


def refused(start, count):
    """count rounds, each asking for another search."""
    return [search_call(f'c{i}', f'question {i}') for i in range(start, start + count)]


def read_call(call_id, path):
    return calls((call_id, 'read_file', {'path': path}))


async def ask(tmp_path, turns, **kwargs):
    """The answer of the service, and the model with the requests it was sent."""
    svc, model = service(tmp_path, turns, **kwargs)
    async with svc:
        return await svc.query_result('look it up', 's1'), model


def ask_about_reads(run):
    """A rule that asks about every read, with nobody there; the run's tools go through the hooks."""
    run.registry._tools = {name: HookedTool(tool) for name, tool in run.registry._tools.items()}
    return RuleGate(parse_permission_rules({'rule': [{'tool': 'read_file', 'action': 'ask'}]}))


def withheld(model, index):
    return isinstance(model.generate.await_args_list[index].args[1], ToolsShownOnly)


# 1. What the model is told ---------------------------------------------------------------------

@pytest.mark.parametrize('gate, steps, rules', [
    ({}, 'search', None),                                             # no asker: pipes, batch runs
    ({'asker': ended_terminal}, 'search', None),
    ({'asker': DenyAsker}, 'search', None),                           # scheduled runs
    ({}, 'ruled', ASK_SEARCH),
    ({'asker': ended_terminal}, 'ruled', ASK_SEARCH),
    ({'asker': DenyAsker}, 'ruled', ASK_SEARCH),
    ({'ask_external': True}, 'external', None),                       # the user's own MCP tools
    ({'ask_external': True, 'asker': ended_terminal}, 'external', None),
    ({'ask_external': True, 'asker': DenyAsker}, 'external', None)])
async def test_the_model_is_told_that_no_one_will_answer(gate, steps, rules):
    gate = {key: value() if key == 'asker' else value for key, value in gate.items()}
    wanted = FakeTool('notes__send', 'external') if steps == 'external' else search_tool()
    before = [(search_tool(), {'query': 'a'})] if steps == 'search' else []
    _, outputs, _, meter = await run_tools(
        gate, *before, (wanted, {'query': 'b'}), rules=parse_permission_rules(rules) if rules else None)
    error = outputs[-1].error
    assert not outputs[-1].success and wanted.calls == []
    assert error.startswith('not executed: ') and error.endswith('. ' + NOTE)
    assert 'did not allow' not in error                               # nobody said no
    assert meter.snapshot()['unanswered'] == 1


# 2. A person who is there ------------------------------------------------------------------------

async def _web_answer(run, decision):
    async with asyncio.timeout(5):
        while not run.approvals:
            await asyncio.sleep(0)
    next(iter(run.approvals.values())).set_result(decision)


async def test_a_refusal_or_a_timeout_by_a_person_reads_as_before():
    async def error_of(asker, *others):
        (_, outputs, _, meter), *_ = await asyncio.gather(run_tools(
            {'asker': asker}, (search_tool(), {'query': 'b'}), rules=parse_permission_rules(ASK_SEARCH)), *others)
        assert 'unanswered' not in meter.snapshot()
        return outputs[0].error

    async def silent(prompt, timeout):
        raise TimeoutError

    said_no = TerminalAsker(TerminalReader(read_fn=lambda prompt: 'n', write=lambda line: None), 5,
                            write=lambda line: None)
    away = TerminalAsker(SimpleNamespace(read_line=silent), 5, write=lambda line: None)
    page, idle = WebRun('r', 's', '', None, None), WebRun('r2', 's', '', None, None)
    no = 'not executed: the user did not allow this call (permission rule 1)'
    assert await error_of(said_no) == no
    assert await error_of(away) == 'not executed: the user did not answer within 5 seconds (permission rule 1)'
    assert await error_of(WebAsker(page, 5), _web_answer(page, 'deny')) == no
    assert await error_of(WebAsker(idle, 0.02)) == (
        'not executed: the user did not answer within 0.02 seconds (permission rule 1)')


async def test_a_person_may_refuse_many_times_without_ending_the_task(tools, tmp_path):
    asker = FakeAsker()                                                # refuses every time
    result, model = await ask(tmp_path, [*refused(1, 7), DONE], asker=asker)
    assert result.content == 'done' and len(asker.asked) == 6 and not withheld(model, 7)
    assert codes(result) == [] and not {'unanswered', 'cut_short'} & set(result.usage)


# 3. A terminal whose input has ended ----------------------------------------------------------------

async def test_an_ended_terminal_is_asked_once_and_again_after_a_new_line():
    lines, prompts, answers = [], [], iter([EOFError, 'next goal', 'y'])

    def read(prompt):
        prompts.append(prompt)
        answer = next(answers)
        if answer is EOFError:
            raise EOFError
        return answer

    reader = TerminalReader(read_fn=read, write=lines.append)
    asker = TerminalAsker(reader, wait_seconds=5, write=lines.append)
    event = {'tool': 'write_file', 'args_preview': {'path': 'a.txt'}}
    first = await asker.ask(event, rule=2)
    shown = len(lines)
    again = await asyncio.gather(*(asker.ask(event, rule=2) for _ in range(3)))
    assert len(prompts) == 1 and len(lines) == shown                  # not asked, nothing printed
    assert not any(d.allow for d in (first, *again)) and {d.reason for d in again} == {first.reason}
    assert 'did not allow' not in first.reason and first.rule == again[0].rule == 2
    # Ctrl+Z at one question of an interactive session: the next line shows that someone is there.
    assert await reader.read_line('> ') == 'next goal'
    assert (await asker.ask(event)).allow and len(prompts) == 3


# 4. Three such rounds end the tool calls --------------------------------------------------------------

@pytest.mark.parametrize('asker', [None, ended_terminal, DenyAsker])
async def test_three_refused_rounds_wrap_up_and_the_answer_is_delivered(tools, tmp_path, asker):
    turns = [*refused(1, 4), search_call('late', 'one more'), ModelTurn('what I have')]
    result, model = await ask(tmp_path, turns, asker=asker and asker())
    assert result.status is TaskStatus.COMPLETED and result.content == 'what I have'
    assert result.usage['cut_short'] == result.step_log[-1]['cut_short'] == 'refused'
    assert [withheld(model, i) for i in range(6)] == [False] * 4 + [True] * 2
    asked = [m.content for m in model.generate.await_args_list[4].args[0] if type(m).__name__ == 'SystemMessage']
    assert 'no more tools can be called' in asked[-1] and 'no one can answer' in asked[-1]
    # The search after the wrap-up did not reach the gate, so it is not counted.
    assert result.usage['unanswered'] == 3 and len(by_name(tools, 'search_web').calls) == 1


async def test_the_same_search_again_gets_one_host_message_not_two(tools, tmp_path):
    # An exact repeat is also a stale round (D-092); its reminder would say that tools may still be called.
    result, model = await ask(tmp_path, [search_call(f'c{i}', 'same') for i in range(4)] + [DONE])
    hosts = [m.content for m in model.generate.await_args_list[4].args[0]
             if type(m).__name__ == 'SystemMessage' and m.content.startswith('HOST:')]
    assert len(hosts) == 1 and 'no more tools' in hosts[0]
    assert result.usage['cut_short'] == 'refused' and 'stall' not in result.usage


async def test_the_refusals_win_when_the_stall_rule_would_end_the_same_round(tools, tmp_path):
    same = [search_call(f'c{i}', 'same') for i in range(4)]
    reads = [read_call(f'r{i}', 'a.txt') for i in range(4)]            # three stale rounds: the one reminder
    result, model = await ask(tmp_path, [same[0], *reads, *same[1:], DONE])
    assert withheld(model, 8) and result.usage['cut_short'] == 'refused'
    assert {k: v for k, v in result.usage['stall'].items() if k != 'unchanged_read'} == {'reminder': 1}


# 5. What starts the count again ----------------------------------------------------------------------

def both(call_id, name, arguments, *, first=False):
    pair = [(call_id, 'search_web', {'query': call_id}), (call_id + 'x', name, arguments)]
    return calls(*(reversed(pair) if first else pair))


TODO = {'items': [{'content': 'search', 'status': 'in_progress'}]}


@pytest.mark.parametrize('between, ends', [
    ([read_call('r', 'a.txt')], False),                               # a call that worked
    ([both('r', 'read_file', {'path': 'a.txt'})], False),             # in one round with a refusal
    ([both('r', 'read_file', {'path': 'a.txt'}, first=True)], False),
    ([read_call('r', 'missing')], True),                              # a failed read neither counts nor clears
    ([calls(('t', 'todo', TODO))], True),                             # nor does the checklist
    ([both('t', 'todo', TODO)], True),
    ([], True)])
async def test_only_a_call_that_worked_starts_the_count_again(tools, tmp_path, between, ends):
    class Read(FakeTool):
        async def invoke(self, arguments):
            source = FailingTool if arguments['path'] == 'missing' else FakeTool
            return await source('read_file').invoke(arguments)

    tools['tools'][2] = Read('read_file', 'read')
    # A refusal in the middle round is one of the three; otherwise a third one follows.
    searches = sum(c.tool_name == 'search_web' for turn in between for c in turn.tool_calls)
    after = refused(5, 1 - searches)
    result, _ = await ask(tmp_path, [*refused(1, 3), *between, *after, DONE])
    assert result.content == 'done'
    assert result.usage.get('cut_short') == ('refused' if ends else None)
    if not ends:
        # Two more refusals are still allowed, the third one ends it.
        tools['tools'][0] = search_tool()
        more = refused(6, 3 - len(after))
        result, _ = await ask(tmp_path, [*refused(1, 3), *between, *after, *more, DONE])
        assert result.usage['cut_short'] == 'refused'


async def test_a_host_tool_counts_as_a_call_that_worked():
    async def note(arguments):
        return HostToolResult('noted')

    host = HostTool(ToolDefinition('note', 'note', {'type': 'object', 'properties': {}}), note)
    reads = [call('read_file', path='f' * i) for i in range(1, 5)]
    run = Run(lambda deps: AgentLoopRunner(deps.model, deps.tool_registry, host_tools=(host,)),
              *reads[:2], call('note'), *reads[2:], reply('done'))
    with using_hooks(HookSet((), (ask_about_reads(run),))):
        result = await run.result()
    assert result.usage['unanswered'] == 4 and 'cut_short' not in result.usage


# 6. Nothing refused is ever sent ----------------------------------------------------------------------

@pytest.mark.parametrize('asker', [None, ended_terminal, DenyAsker])
async def test_a_refused_search_never_runs(tools, tmp_path, asker):
    await ask(tmp_path, [*refused(1, 4), DONE, DONE], asker=asker and asker())
    assert by_name(tools, 'search_web').calls == [{'query': 'question 1'}]


# 7. Permission rules -----------------------------------------------------------------------------------

async def test_an_allowing_rule_works_as_before(tools, tmp_path):
    allow = {'rule': [{'tool': 'search_web', 'action': 'allow'}]}
    result, model = await ask(tmp_path, [*refused(1, 5), DONE], permission_rules=parse_permission_rules(allow))
    assert len(by_name(tools, 'search_web').calls) == 5 and not withheld(model, 5)
    assert codes(result) == [] and not {'unanswered', 'cut_short'} & set(result.usage)


@pytest.mark.parametrize('rule, searches, error', [
    ({'action': 'allow', 'max_calls': 2}, 2,
     'denied by permission rule 1: this task already made 2 calls (limit 2)'),
    ({'action': 'deny'}, 0, 'denied by permission rule 1')])
async def test_a_deny_rule_and_a_call_limit_read_as_before(tools, tmp_path, rule, searches, error):
    rules = parse_permission_rules({'rule': [{'tool': 'search_web', **rule}]})
    result, model = await ask(tmp_path, [*refused(1, 6), DONE], permission_rules=rules)
    assert len(by_name(tools, 'search_web').calls) == searches
    assert f'"error": "not executed: {error}"' in tool_message_texts(model, 6)[-1]
    assert codes(result) == [] and not {'unanswered', 'cut_short'} & set(result.usage)


# 8. What the user sees --------------------------------------------------------------------------------

async def test_the_notes_are_in_the_usage_the_command_line_and_the_history(tools, tmp_path):
    from app.agent.__main__ import report
    assert NOTICES['unanswered'] == UNANSWERED and NOTICES['cut_short.refused'] == REFUSED
    svc, _ = service(tmp_path, [*refused(1, 4), DONE, search_call('d1'), search_call('d2'), DONE, DONE],
                     memory_directory=tmp_path / 'archive')
    async with svc:
        ended = await svc.query_result('look it up', 's1')
        once = await svc.query_result('once more', 's1')
        plain = await svc.query_result('no search', 's1')
        turns = await svc.session_turns('s1')
    assert codes(ended) == ['cut_short.refused', 'unanswered'] and ended.usage['unanswered'] == 3
    assert codes(once) == ['unanswered'] and once.usage['unanswered'] == 1
    assert codes(plain) == [] and 'unanswered' not in plain.usage
    lines = []
    report(ended, lines.append)
    assert [line for line in lines if line.startswith('\n注意')] == [f'\n{REFUSED}', f'\n{UNANSWERED}']
    shown = [[n['text'] for n in turn['usage'].get('notices', ())] for turn in turns]
    assert sorted(shown, key=len) == [[], [UNANSWERED], [REFUSED, UNANSWERED]]
    assert sorted(turn['usage'].get('unanswered', 0) for turn in turns) == [0, 1, 3]


async def test_the_schedule_panel_shows_them(tools, tmp_path):
    turns = [(turn, 20, 5) for turn in [*refused(1, 4), loop_reply('what I have')]]
    status = await _process(tmp_path, _MeteredModel(turns), _task(), DAY)
    assert status['last_status'] == 'completed' and status['last_notices'] == [REFUSED, UNANSWERED]


@pytest.mark.parametrize('value', [0, -1, True, '3', None, 1.0])
def test_a_malformed_count_says_nothing(value):
    assert answer_notices({'unanswered': value}) == []
    assert 'unanswered' not in (_history_usage({'model_calls': 1, 'unanswered': value}) or {})


# 9. Members, the trace and the limits ------------------------------------------------------------------

async def test_the_lead_is_told_why_a_member_stopped():
    run = Run(team(), call('delegate', task='read them'), *[call('read_file', path='f' * i) for i in range(1, 4)],
              reply('half'), reply('the lead'))
    with using_hooks(HookSet((), (ask_about_reads(run),))):
        result = await run.result()
    [report] = run.reports()
    assert report['result'] == 'half'
    assert report['note'] == ("the host ended the member early because it kept making calls that need the user's "
                              'confirmation, and no one can answer in this task. The work or the result may be '
                              'incomplete.')
    assert codes(result) == ['unanswered'] and result.usage['unanswered'] == 3   # the lead itself was not cut short


async def test_the_trace_and_the_limits_table_show_it():
    taint = TaintState(source='search_web')
    recorded = []
    with using_hooks(HookSet((SimpleNamespace(observe=recorded.append),),
                             (RuleGate(PermissionRules(()), taint=taint),))):
        await HookedTool(search_tool()).invoke({'query': 'SECRET_QUERY'})
    text = render_text(build_trace([*recorded, {'type': 'scope_start', 'span_id': 'S', 'kind': 'step', 'index': 1},
                                    {'type': 'scope_end', 'span_id': 'S', 'seconds': 1.0},
                                    {'type': 'step', 'step': 1, 'outcome': 'succeeded', 'cut_short': 'refused'}]))
    assert '没有人可以确认' in text and '反复尝试没人确认的调用后收尾' in text and 'SECRET_QUERY' not in str(recorded)
    rows = RunLimits(LoopOptions(), None, SimpleNamespace(member_timeout_seconds=1, max_delegations=1,
                                                          member_tool_calls=1), 1, 1, 1, 1).rows()
    assert ('任务', '没有人可以确认：连续几轮只有这样的拒绝就收尾', '3 轮') in rows


@pytest.mark.parametrize('value, kept', [
    *[(reason, reason) for reason in ('rounds', 'calls', 'stall', 'refused')],
    ('odd', None), (True, None), (['refused'], None), (None, None)])
def test_the_bench_row_keeps_every_known_reason(value, kept):
    from bench.run_bench import usage_fields
    record = {'usage': {}, 'steps': [{'outcome': 'succeeded', 'tools': [], 'cut_short': value}]}
    assert usage_fields(record)['cut_short'] == kept
