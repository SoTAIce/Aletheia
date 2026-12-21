"""D-123: an answer given after the tool budget ran out (rounds, calls) or after the stall wrap-up is
marked: step log, usage, command line, trace view and bench row. The task still completes; normal
answers are unchanged. docs/budget_exhausted_plan.md. No model is called."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.agent_loop import LOOP_STEP, AgentLoopRunner, LoopOptions
from app.agent.loop_run import LoopRun
from app.agent.run_meter import RunMeter, metering
from app.agent.runtime import CUT_SHORT_NOTICES, UNVERIFIED_NOTICE
from app.agent.step_models import ModelTurn, ToolCall, ToolDefinition, ToolOutput, ToolsShownOnly
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.tools.tool_registry import ToolRegistry

BUDGET = CUT_SHORT_NOTICES['rounds']
STALL = CUT_SHORT_NOTICES['stall']


class Scripted:
    def __init__(self, *turns):
        self.turns, self.requests = list(turns), []

    async def generate(self, messages, tools):
        self.requests.append((list(messages), tools))
        return self.turns.pop(0)


def turn(*calls):
    return ModelTurn(tool_calls=tuple(ToolCall(call_id, name, args) for call_id, name, args in calls))


def read(call_id, path='a.py', **args):
    return turn((call_id, 'read_file', {'path': path, **args}))


def registry(files=None):
    files = files if files is not None else {'a.py': 'print(1)\n' * 20, 'b.py': 'b = 2\n', 'c.py': 'c = 3\n'}

    def read_file(args):
        return ToolOutput(True, files.get(args['path'], ''))

    def search_files(args):
        return ToolOutput(True, f"{args['pattern']}: 0 matches")

    def write_file(args):
        files[args['path']] = args['content']
        return ToolOutput(True, 'written')

    reg = ToolRegistry()
    for name, invoke in (('read_file', read_file), ('search_files', search_files), ('write_file', write_file)):
        reg.register(SimpleNamespace(definition=ToolDefinition(name, name, {'type': 'object'}),
                                     invoke=AsyncMock(side_effect=invoke)))
    return reg


async def run(model, options=None, reg=None):
    options = options or LoopOptions()
    loop = LoopRun(RunMemory(RunState('user', 'explain the code')), model, reg or registry(),
                   runner_factory=lambda deps: AgentLoopRunner(deps.model, deps.tool_registry, options),
                   step_description=LOOP_STEP)
    with metering(RunMeter()):
        return await loop.run()


def cli_lines(result):
    from app.agent.__main__ import report
    out = []
    report(result, out.append)
    return out


# ------------------------------------------------------------------ the three reasons
async def test_rounds_used_up():
    model = Scripted(read('r1'), read('r2', 'b.py'), ModelTurn('what I have so far'))
    result = await run(model, LoopOptions(max_tool_rounds=2))
    assert isinstance(model.requests[-1][1], ToolsShownOnly)
    assert result.status is TaskStatus.COMPLETED and result.content == 'what I have so far'
    assert result.step_log[-1]['cut_short'] == 'rounds' and result.usage['cut_short'] == 'rounds'
    assert any(BUDGET in line for line in cli_lines(result))


async def test_calls_used_up_inside_one_round():
    many = turn(('r1', 'read_file', {'path': 'a.py'}), ('r2', 'read_file', {'path': 'b.py'}),
                ('r3', 'read_file', {'path': 'c.py'}), ('r4', 'read_file', {'path': 'a.py', 'start_line': 2}),
                ('r5', 'read_file', {'path': 'b.py', 'start_line': 2}))
    model = Scripted(many, ModelTurn('partial'))
    result = await run(model, LoopOptions(max_tool_calls=3))
    replies = [json.loads(m.content) for m in model.requests[-1][0] if getattr(m, 'role', None) == 'tool']
    assert [r['error'] for r in replies[3:]] == ['not executed: the tool budget is used up'] * 2
    assert result.status is TaskStatus.COMPLETED
    assert result.usage['cut_short'] == 'calls' and any(BUDGET in line for line in cli_lines(result))


async def test_stall_wrap_up():
    stale = [turn((f's{i}', 'search_files', {'pattern': f'p{i}', 'path': 'a.py'})) for i in range(6)]
    model = Scripted(read('r1'), *stale, ModelTurn('what I have'))
    result = await run(model)
    assert result.status is TaskStatus.COMPLETED and result.content == 'what I have'
    assert result.usage['cut_short'] == 'stall'
    lines = cli_lines(result)
    assert any(STALL in line for line in lines) and not any(BUDGET in line for line in lines)


# ------------------------------------------------------------------ what is not marked
async def test_a_normal_answer_is_not_marked():
    model = Scripted(read('r1'), ModelTurn('done'))
    result = await run(model)
    assert 'cut_short' not in result.step_log[-1] and 'cut_short' not in result.usage
    assert not any('注意：这次任务' in line for line in cli_lines(result))


async def test_an_answer_in_the_last_allowed_round_is_not_marked():
    # Two rounds allowed; the model answers in its second request, before the budget is used up.
    model = Scripted(read('r1'), ModelTurn('done'))
    result = await run(model, LoopOptions(max_tool_rounds=2))
    assert 'cut_short' not in result.usage


async def test_using_up_the_budget_exactly_when_done_is_still_marked():
    # By design: the host cannot tell a finished answer from an unfinished one.
    model = Scripted(read('r1'), ModelTurn('complete answer'))
    result = await run(model, LoopOptions(max_tool_rounds=1))
    assert result.content == 'complete answer' and result.usage['cut_short'] == 'rounds'


async def test_a_tool_call_after_the_wrap_up_still_fails_as_before():
    model = Scripted(read('r1'), read('r2'), read('r3'))
    result = await run(model, LoopOptions(max_tool_rounds=1))
    assert result.status is TaskStatus.FAILED and result.failure_kind == 'limit'
    assert 'cut_short' not in (result.usage or {})
    assert 'cut_short' not in result.step_log[-1]


async def test_both_notices_when_unverified_too():
    from app.agent.step_models import ToolOutput as Out
    reg = registry()
    reg.register(SimpleNamespace(definition=ToolDefinition('run_tests', 'run_tests', {'type': 'object'}),
                                 invoke=AsyncMock(return_value=Out(True, 'exit code 0; 1s\n1 passed'))))
    write = turn(('w', 'write_file', {'path': 'a.py', 'content': 'x = 1\n'}))
    model = Scripted(write, ModelTurn('changed it'))
    result = await run(model, LoopOptions(max_tool_rounds=1, remind_to_run=True), reg)
    assert result.usage['unverified_changes'] is True and result.usage['cut_short'] == 'rounds'
    lines = cli_lines(result)
    assert any(UNVERIFIED_NOTICE in line for line in lines) and any(BUDGET in line for line in lines)


# ------------------------------------------------------------------ records
async def test_the_bench_row_and_the_trace_view():
    from app.agent.trace_view import _line
    from bench.run_bench import usage_fields

    model = Scripted(read('r1'), ModelTurn('partial'))
    result = await run(model, LoopOptions(max_tool_rounds=1))
    record = {'usage': result.usage, 'steps': list(result.step_log)}
    assert usage_fields(record)['cut_short'] == 'rounds'
    assert usage_fields({'usage': {}, 'steps': [{'outcome': 'succeeded', 'tools': []}]})['cut_short'] is None
    step = {'kind': 'step', 'label': '1', 'status': 'ok', 'seconds': 1.0,
            'attrs': {'outcome': 'succeeded', 'runner': 'agent_loop', 'cut_short': 'rounds'}}
    assert '额度用完后收尾' in _line(step)
    assert '打转后收尾' in _line({**step, 'attrs': {**step['attrs'], 'cut_short': 'stall'}})
    assert '收尾' not in _line({**step, 'attrs': {'outcome': 'succeeded', 'runner': 'agent_loop'}})


def test_the_web_page_gets_the_texts_from_the_backend():
    # D-127: the texts travel in usage.notices; the page keeps no copy of them.
    from pathlib import Path
    from app.agent.notices import answer_notices
    script = (Path(__file__).resolve().parent.parent / 'app' / 'api' / 'static' / 'app.js').read_text(encoding='utf-8')
    for reason, text in CUT_SHORT_NOTICES.items():
        assert text not in script
        assert answer_notices({'cut_short': reason}) == [{'code': f'cut_short.{reason}', 'text': text}]
    assert answer_notices({'cut_short': 'odd'}) == []


async def test_a_contract_repair_withholds_tools_but_is_not_marked():
    from app.agent.output_contract import OutputContract
    from loop_fakes import started_context
    schema = {'type': 'object', 'required': ['n'], 'properties': {'n': {'type': 'integer'}}}
    model = Scripted(ModelTurn('{"n": "ten"}'), ModelTurn('{"n": 10}'))
    runner = AgentLoopRunner(model, registry(), output_contract=OutputContract(schema))
    with metering(RunMeter()):
        out = await runner.run(started_context(goal='count'))
    assert out.output == {'n': 10} and isinstance(model.requests[1][1], ToolsShownOnly)
    assert runner.cut_short is None
