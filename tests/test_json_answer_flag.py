"""D-125: a final answer that is still a JSON object after the host's one reminder is kept as it is
and flagged: step log, usage, command line, web page, trace view and bench row. Normal answers and
the D-115 cases that are unwrapped, retried or skipped are not flagged. docs/json_answer_flag_plan.md.
No model is called."""

import json
from pathlib import Path
from types import SimpleNamespace

from app.agent.agent_loop import LOOP_STEP, AgentLoopRunner, LoopOptions
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions
from app.agent.hooks import HookSet, using_hooks
from app.agent.loop_run import LoopRun
from app.agent.output_contract import OutputContract
from app.agent.run_meter import RunMeter, metering
from app.agent.runtime import JSON_ANSWER_NOTICE
from app.agent.step_models import ModelTurn, StepOutcome, ToolCall, ToolDefinition, ToolOutput
from app.agent.trace_view import _line, build_trace, render_text
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.services.rag_agent_service import _history_usage
from app.tools.tool_registry import ToolRegistry
from loop_fakes import started_context

MULTI = '{"verdict":"BLOCK","reason":"the answer should repeat the line"}'
FINAL = '{"type":"final","text":"note.txt has one line."}'


class Scripted:
    def __init__(self, *turns):
        self.turns, self.requests = list(turns), []

    async def generate(self, messages, tools):
        self.requests.append((list(messages), tools))
        return self.turns.pop(0)


async def run(model, goal='say what note.txt contains', output_contract=None):
    loop = LoopRun(RunMemory(RunState('user', goal)), model, ToolRegistry(),
                   runner_factory=lambda deps: AgentLoopRunner(deps.model, deps.tool_registry, LoopOptions(),
                                                               output_contract=output_contract),
                   step_description=LOOP_STEP)
    with metering(RunMeter()):
        return await loop.run()


def cli_lines(result):
    from app.agent.__main__ import report
    out = []
    report(result, out.append)
    return out


# ------------------------------------------------------------------ flagged
async def test_json_kept_after_the_reminder_is_flagged():
    model = Scripted(ModelTurn(MULTI), ModelTurn(FINAL))
    result = await run(model)
    assert result.status is TaskStatus.COMPLETED and result.content == FINAL
    assert len(model.requests) == 2
    assert result.step_log[-1]['json_answer'] is True
    assert result.usage['json_answer'] is True
    assert result.usage['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 1, 'kept': 1}
    assert any(JSON_ANSWER_NOTICE in line for line in cli_lines(result))


# ------------------------------------------------------------------ not flagged
async def test_plain_answer_is_unchanged():
    result = await run(Scripted(ModelTurn('one line')))
    assert 'json_answer' not in result.usage and 'json_answer' not in result.step_log[-1]
    assert 'answer_envelope' not in result.usage
    assert not any(JSON_ANSWER_NOTICE in line for line in cli_lines(result))


async def test_plain_text_after_the_reminder_is_not_flagged():
    result = await run(Scripted(ModelTurn(MULTI), ModelTurn('one line')))
    assert result.content == 'one line'
    assert 'json_answer' not in result.usage
    assert result.usage['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 1}


async def test_single_field_after_the_reminder_is_unwrapped_not_flagged():
    result = await run(Scripted(ModelTurn(MULTI), ModelTurn('{"answer":"one line"}')))
    assert result.content == 'one line' and 'json_answer' not in result.usage


async def test_single_field_alone_is_unwrapped_not_flagged():
    result = await run(Scripted(ModelTurn('{"answer":"one line"}')))
    assert result.content == 'one line' and 'json_answer' not in result.usage


async def test_hollow_after_the_reminder_is_retried_not_flagged():
    result = await run(Scripted(ModelTurn(MULTI), ModelTurn('{}'), ModelTurn('one line')))
    assert result.content == 'one line' and 'json_answer' not in result.usage


async def test_goal_asking_for_json_is_not_checked_or_flagged():
    model = Scripted(ModelTurn(MULTI))
    result = await run(model, goal='return the verdict as JSON')
    assert result.content == MULTI and len(model.requests) == 1
    assert 'json_answer' not in result.usage and 'answer_envelope' not in result.usage


async def test_output_contract_is_not_checked_or_flagged():
    contract = OutputContract({'type': 'object', 'required': ['verdict']})
    model = Scripted(ModelTurn(MULTI))
    result = await run(model, output_contract=contract)
    assert result.status is TaskStatus.COMPLETED and len(model.requests) == 1
    assert 'json_answer' not in result.usage


async def test_a_failed_task_is_not_flagged():
    model = Scripted(ModelTurn(MULTI), ModelTurn(tool_calls=(ToolCall('x', 'no_such_tool', {}),)),
                     ModelTurn(tool_calls=(ToolCall('y', 'no_such_tool', {}),)),
                     ModelTurn(tool_calls=(ToolCall('z', 'no_such_tool', {}),)))
    result = await run(model)
    assert result.status is TaskStatus.FAILED
    assert 'json_answer' not in (result.usage or {})


# ------------------------------------------------------------------ records
async def test_event_and_trace_view_carry_only_the_kind():
    events = []
    observer = SimpleNamespace(observe=events.append)
    runner = AgentLoopRunner(Scripted(ModelTurn(MULTI), ModelTurn(MULTI)), ToolRegistry(), LoopOptions())
    with using_hooks(HookSet((observer,))):
        out = await runner.run(started_context(goal='answer'))
    assert out.outcome is StepOutcome.SUCCEEDED and runner.json_answer is True
    kinds = [e['result'] for e in events if e.get('type') == 'answer_envelope']
    assert kinds == ['reminded', 'kept']
    assert 'BLOCK' not in json.dumps(events)
    records = [{'type': 'audit', 'version': 2, 'trace': True, 'events': 0, 'dropped': 0},
               {'t': 0.0, 'type': 'task_start', 'task_id': 'abcdef12', 'span_id': 'T', 'parent_id': None},
               {'t': 0.1, 'type': 'answer_envelope', 'result': 'kept', 'parent_id': 'T'}]
    assert '外壳：照收 JSON' in render_text(build_trace(records))
    step = {'kind': 'step', 'label': '1', 'status': 'ok', 'seconds': 1.0,
            'attrs': {'outcome': 'succeeded', 'runner': 'agent_loop', 'json_answer': True}}
    assert '回答是 JSON' in _line(step)
    assert '回答是 JSON' not in _line({**step, 'attrs': {'outcome': 'succeeded', 'runner': 'agent_loop'}})


async def test_the_bench_row():
    from bench.run_bench import usage_fields
    result = await run(Scripted(ModelTurn(MULTI), ModelTurn(MULTI)))
    assert usage_fields({'usage': result.usage, 'steps': list(result.step_log)})['json_answer'] is True
    assert usage_fields({'usage': {}, 'steps': [{'outcome': 'succeeded', 'tools': []}]})['json_answer'] is False


def test_the_web_page_and_the_history_whitelist():
    script = (Path(__file__).resolve().parent.parent / 'app' / 'api' / 'static' / 'app.js').read_text(encoding='utf-8')
    assert JSON_ANSWER_NOTICE not in script and 'usage.notices' in script   # D-127: the backend sends the text
    assert _history_usage({'model_calls': 1, 'json_answer': True})['json_answer'] is True
    assert 'json_answer' not in (_history_usage({'model_calls': 1, 'json_answer': 'yes'}) or {})


async def test_team_member_kept_json_is_flagged_on_the_member():
    registry = ToolRegistry()
    registry.register(SimpleNamespace(
        definition=ToolDefinition('read_file', 'read', {'type': 'object', 'properties': {'path': {'type': 'string'}}}),
        invoke=lambda args: ToolOutput(True, 'x = 1')))
    model = Scripted(
        ModelTurn(tool_calls=(ToolCall('l1', 'delegate', {'task': 'read notes.txt and summarize'}),)),
        ModelTurn(MULTI), ModelTurn(MULTI),
        ModelTurn('Summary: x = 1'),
    )
    with metering(RunMeter()) as meter:
        out = await DelegatingLoopRunner(model, registry, DelegationOptions()).run(started_context(goal='summarize'))
    assert out.outcome is StepOutcome.SUCCEEDED and out.content == 'Summary: x = 1'
    assert meter.snapshot()['answer_envelope']['kept'] == 1
