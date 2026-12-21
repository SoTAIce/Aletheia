"""The task context sent back as the final answer counts as an empty reply (D-119)."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent.agent_loop import AgentLoopRunner, LoopOptions, _context_message
from app.agent.answer_repairs import context_echo as _context_echo
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions
from app.agent.hooks import HookSet, using_hooks
from app.agent.loop_run import LoopRun
from app.agent.output_contract import OutputContract
from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import ModelTurn, StepOutcome, SystemMessage, ToolCall, ToolDefinition, ToolOutput
from app.agent.step_runner import StepContractError, StepFormatError
from app.agent.trace_view import build_trace, render_text
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.tools.tool_registry import ToolRegistry
from loop_fakes import started_context

ECHO_REMINDER = ('HOST: your reply repeats the task context the host sent you; that is not an answer. '
                 'Answer the active goal in plain text, using the tool results above, or call a tool.')


class ScriptedModel:
    """Replies in order; a callable turn gets the request messages and returns the reply."""

    def __init__(self, *turns) -> None:
        self._turns = list(turns)
        self.requests: list[tuple[tuple, object]] = []

    async def generate(self, messages, tools=()):
        self.requests.append((tuple(messages), tools))
        turn = self._turns.pop(0)
        return turn(messages) if callable(turn) else turn


def echo(messages) -> ModelTurn:
    """The first user message (the host's task context) sent back unchanged."""
    return ModelTurn(messages[1].content)


# ---- 1. Recognition ----

def test_recognizes_the_echo_in_its_forms():
    ctx = started_context(goal='总结两次搜索', pins=(('earlier turn', 'conversation_memory'),))
    full = _context_message(ctx)
    assert _context_echo(full, ctx)
    assert _context_echo('```json\n' + full + '\n```', ctx)
    assert _context_echo(json.dumps({'task_id': ctx.task_id, 'pinned_contexts': []}), ctx)
    assert _context_echo(json.dumps({'active_goal': ctx.active_goal, 'pinned_contexts': []}, ensure_ascii=False), ctx)


@pytest.mark.parametrize('make', [
    lambda c: json.dumps({'task_id': 'another-task', 'active_goal': 'x', 'pinned_contexts': []}),
    lambda c: json.dumps({'active_goal': c.active_goal}, ensure_ascii=False),
    lambda c: json.dumps({'active_goal': 'a different goal', 'pinned_contexts': []}),
    lambda c: '前言 ' + json.dumps({'task_id': c.task_id}),
    lambda c: json.dumps([{'task_id': c.task_id}]),
    lambda c: f'任务编号是 {c.task_id}，答案是 42。',
    lambda c: '{"answer": "x", "confidence": 0.9}',
    lambda c: '{not json',
])
def test_does_not_mistake_other_replies(make):
    ctx = started_context(goal='总结两次搜索')
    assert not _context_echo(make(ctx), ctx)


# ---- 2. Handling ----

async def test_echo_once_gets_its_own_reminder_then_plain_answer_finishes():
    model = ScriptedModel(echo, ModelTurn('最终答案'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='回答问题'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == '最终答案'
    assert len(model.requests) == 2
    assert runner.format_repair_count == 1
    sent = model.requests[1][0]
    assert isinstance(sent[-1], SystemMessage) and sent[-1].content == ECHO_REMINDER
    # The echoed text is not kept in the conversation.
    assert len(sent) == len(model.requests[0][0]) + 1
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 0, 'echo': 1}


def _run(model):
    return LoopRun(
        RunMemory(RunState('u1', '回答问题')), model, ToolRegistry(),
        runner_factory=lambda d: AgentLoopRunner(d.model, d.tool_registry, LoopOptions()),
        step_description='step',
    ).run()


async def test_three_echoes_fail_like_empty_replies():
    empty_res = await _run(ScriptedModel(ModelTurn(''), ModelTurn(''), ModelTurn('')))
    model = ScriptedModel(echo, echo, echo)
    res = await _run(model)
    assert res.status is TaskStatus.FAILED
    assert res.failure_kind == empty_res.failure_kind
    assert res.user_message == empty_res.user_message
    assert len(model.requests) == 3
    assert res.usage['answer_envelope']['echo'] == 3


async def test_echo_and_empty_share_one_count():
    model = ScriptedModel(echo, ModelTurn(''), echo)
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with pytest.raises(StepFormatError):
        await runner.run(started_context(goal='回答问题'))
    assert len(model.requests) == 3


async def test_goal_mentioning_json_still_checks_for_echo():
    model = ScriptedModel(echo, ModelTurn('{"answer": 1}'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    out = await runner.run(started_context(goal='给我一个 JSON 例子'))
    assert out.content == '{"answer": 1}'
    assert model.requests[1][0][-1].content == ECHO_REMINDER


async def test_output_contract_still_checks_for_echo():
    schema = {'type': 'object', 'properties': {'content': {'type': 'string'}}, 'required': ['content']}
    model = ScriptedModel(echo, ModelTurn('{"content": "好的"}'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions(), output_contract=OutputContract(schema))
    out = await runner.run(started_context(goal='提取内容'))
    assert out.output == {'content': '好的'}
    assert model.requests[1][0][-1].content == ECHO_REMINDER


async def test_echo_during_contract_repair_fails_the_contract():
    schema = {'type': 'object', 'properties': {'content': {'type': 'string'}}, 'required': ['content']}
    model = ScriptedModel(ModelTurn('not json at all'), echo)
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions(), output_contract=OutputContract(schema))
    with pytest.raises(StepContractError):
        await runner.run(started_context(goal='提取内容'))


async def test_echo_during_citation_repair_delivers_previous_answer_flagged():
    events = []
    model = ScriptedModel(ModelTurn('Original answer [ref:42].'), echo)
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with using_hooks(HookSet([SimpleNamespace(observe=events.append)])):
        out = await runner.run(started_context(goal='q'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == 'Original answer [ref:42].'
    assert out.citation_problems == (42,)
    assert [e['result'] for e in events if e.get('type') == 'citation_check'] == ['repair', 'flagged']


async def test_team_member_echo_is_caught_too():
    async def read_invoke(args):
        return ToolOutput(True, 'x = 1')

    registry = ToolRegistry()
    registry.register(SimpleNamespace(
        definition=ToolDefinition('read_file', 'read', {'type': 'object', 'properties': {'path': {'type': 'string'}}}),
        invoke=read_invoke,
    ))
    model = ScriptedModel(
        ModelTurn(tool_calls=(ToolCall('l1', 'delegate', {'task': 'read notes.txt and summarize'}),)),
        ModelTurn(tool_calls=(ToolCall('w1', 'read_file', {'path': 'notes.txt'}),)),
        echo,
        ModelTurn('notes say x = 1'),
        echo,
        ModelTurn('Summary: x = 1'),
    )
    runner = DelegatingLoopRunner(model, registry, DelegationOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='summarize notes'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == 'Summary: x = 1'
    assert meter.snapshot()['answer_envelope']['echo'] == 2


# ---- 3. Records ----

async def test_echo_event_carries_no_text_and_shows_in_trace():
    secret = 'SECRET_GOAL_TOKEN_919'
    events = []
    model = ScriptedModel(echo, ModelTurn('done'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with using_hooks(HookSet((SimpleNamespace(observe=events.append),))):
        await runner.run(started_context(goal=secret))
    env = [e for e in events if e.get('type') == 'answer_envelope']
    assert env == [{'type': 'answer_envelope', 'result': 'echo', 'parent_id': None}]
    assert secret not in json.dumps(env)

    records = [
        {'type': 'audit', 'version': 2, 'trace': True, 'events': 0, 'dropped': 0},
        {'t': 0.0, 'type': 'task_start', 'task_id': 'abcdef12', 'span_id': 'T', 'parent_id': None},
        {'t': 0.1, 'type': 'answer_envelope', 'result': 'echo', 'parent_id': 'T'},
    ]
    assert '外壳：回声' in render_text(build_trace(records))


async def test_other_envelopes_keep_three_counts():
    model = ScriptedModel(ModelTurn('{}'), ModelTurn('答案'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        await runner.run(started_context(goal='回答问题'))
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 1, 'reminded': 0}
