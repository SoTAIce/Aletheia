"""The task context sent back as the final answer counts as an empty reply (D-119); in front of an
answer it is cut off (D-148)."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent.agent_loop import AgentLoopRunner, LoopOptions, _context_message
from app.agent.answer_repairs import context_echo as _context_echo, cut_leading_echo
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions, ExploreLoopRunner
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
    lambda full, fenced: full + '\n\n' + full,
    lambda full, fenced: full + full,
    lambda full, fenced: '\n\n'.join([full] * 3) + '\n',
    lambda full, fenced: fenced + '\n' + fenced,
    lambda full, fenced: full + '\n' + fenced + '\n\n' + full,
], ids=['twice', 'twice without a gap', 'three times', 'two blocks', 'mixed'])
def test_several_copies_and_nothing_else_are_an_echo(make):
    ctx = started_context(goal='总结两次搜索', pins=(('earlier turn', 'conversation_memory'),))
    full = _context_message(ctx)
    text = make(full, '```json\n' + full + '\n```')
    assert _context_echo(text, ctx) and cut_leading_echo(text, ctx) is None


@pytest.mark.parametrize('make', [
    lambda c: json.dumps({'task_id': 'another-task', 'active_goal': 'x', 'pinned_contexts': []}),
    lambda c: json.dumps({'active_goal': c.active_goal}, ensure_ascii=False),
    lambda c: json.dumps({'active_goal': 'a different goal', 'pinned_contexts': []}),
    lambda c: '前言 ' + json.dumps({'task_id': c.task_id}),
    lambda c: json.dumps([{'task_id': c.task_id}]),
    lambda c: f'任务编号是 {c.task_id}，答案是 42。',
    lambda c: '{"answer": "x", "confidence": 0.9}',
    lambda c: '{not json',
    lambda c: '',
    # Several objects, and not all of them are this task's context.
    lambda c: _context_message(c) + '\n' + json.dumps({'task_id': 'another-task', 'active_goal': 'x'}),
    lambda c: json.dumps({'task_id': 'another-task', 'active_goal': 'x'}) + '\n' + _context_message(c),
    lambda c: _context_message(c) + '\n' + _context_message(c) + '\n答案是 42。',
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


async def test_several_copies_are_reminded_and_share_the_count():
    def twice(messages):
        return ModelTurn(messages[1].content + '\n\n' + messages[1].content)

    model = ScriptedModel(twice, ModelTurn('最终答案'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='回答问题'))
    assert out.content == '最终答案' and runner.format_repair_count == 1
    sent = model.requests[1][0]
    assert sent[-1].content == ECHO_REMINDER and len(sent) == len(model.requests[0][0]) + 1
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 0, 'echo': 1}

    model = ScriptedModel(twice, ModelTurn(''), twice)
    with pytest.raises(StepFormatError):
        await AgentLoopRunner(model, ToolRegistry(), LoopOptions()).run(started_context(goal='回答问题'))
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


# ---- 4. The context in front of an answer (D-148) ----

BODY = '```python\nclass Inventory:\n    def add(self, sku):\n        return {"task_id": sku}\n```'


def echo_then(body, sep='\n\n\n'):
    """The task context sent back, with an answer behind it."""
    return lambda messages: ModelTurn(messages[1].content + sep + body)


@pytest.mark.parametrize('front', [
    lambda c: _context_message(c),
    lambda c: json.dumps({'task_id': c.task_id}),
    lambda c: json.dumps({'active_goal': c.active_goal, 'pinned_contexts': []}, ensure_ascii=False),
    lambda c: '```json\n' + _context_message(c) + '\n```',
    lambda c: '```\r\n' + json.dumps({'task_id': c.task_id}) + '\r\n```',
    lambda c: _context_message(c) + '\n' + _context_message(c),
    lambda c: '```json\n' + _context_message(c) + '\n```\n\n' + _context_message(c),
], ids=['whole', 'task_id', 'goal', 'fenced', 'plain fence', 'twice', 'twice mixed'])
@pytest.mark.parametrize('body', [BODY, '答案是 42。', '{"a": 1}', '{"a": 1}\n{"b": 2}'])
def test_the_context_in_front_is_cut_and_the_answer_kept(front, body):
    ctx = started_context(goal='总结两次搜索', pins=(('earlier turn', 'conversation_memory'),))
    assert cut_leading_echo(front(ctx) + '\n\n' + body, ctx) == body


@pytest.mark.parametrize('make', [
    lambda c: json.dumps({'task_id': 'another-task', 'active_goal': 'x', 'pinned_contexts': []}) + '\n答案',
    lambda c: json.dumps({'active_goal': c.active_goal}, ensure_ascii=False) + '\n答案',
    lambda c: json.dumps({'active_goal': 'a different goal', 'pinned_contexts': []}) + '\n答案',
    lambda c: '{"answer": "x", "confidence": 0.9}',
    lambda c: '{"answer": "x"}\n\n以上是结果。',
    lambda c: '```json\n{"answer": "x"}\n```\n以上是结果。',
    lambda c: '前言\n' + _context_message(c) + '\n答案',
    lambda c: '答案的前半\n' + _context_message(c) + '\n答案的后半',
    lambda c: '答案\n\n' + _context_message(c),
    lambda c: '{"a": 1}\n' + _context_message(c) + '\n答案',
    lambda c: '[' + _context_message(c) + ']\n答案',
    lambda c: _context_message(c)[:-1] + '\n答案',                       # not a complete object
    lambda c: '```json\n' + _context_message(c) + '\n答案\n```',         # the block holds more than the context
    lambda c: '```python\n' + _context_message(c) + '\n```\n答案',
    lambda c: '',
    # Nothing behind it: the whole reply is the context, which D-119 handles as before.
    lambda c: _context_message(c),
    lambda c: '```json\n' + _context_message(c) + '\n```\n',
    lambda c: _context_message(c) + '\n\n' + _context_message(c),
])
def test_everything_else_is_left_alone(make):
    ctx = started_context(goal='总结两次搜索')
    assert cut_leading_echo(make(ctx), ctx) is None


async def test_the_answer_behind_the_context_is_delivered_without_another_call():
    model = ScriptedModel(echo_then(BODY))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='修复库存'))
    assert out.outcome is StepOutcome.SUCCEEDED and out.content == BODY
    assert len(model.requests) == 1 and runner.format_repair_count == 0 and not runner.json_answer
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 0, 'echo_cut': 1}


async def test_an_empty_object_behind_the_context_is_still_an_empty_answer():
    model = ScriptedModel(echo_then('{}'), ModelTurn('答案'))
    with metering(RunMeter()) as meter:
        out = await AgentLoopRunner(model, ToolRegistry(), LoopOptions()).run(started_context(goal='回答问题'))
    assert out.content == '答案'
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 1, 'reminded': 0, 'echo_cut': 1}


async def test_the_output_contract_sees_the_answer_only():
    schema = {'type': 'object', 'properties': {'content': {'type': 'string'}}, 'required': ['content']}
    model = ScriptedModel(echo_then('{"content": "好的"}'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions(), output_contract=OutputContract(schema))
    out = await runner.run(started_context(goal='提取内容'))
    assert out.output == {'content': '好的'} and out.content == '{"content": "好的"}'
    # In the one repair turn too.
    model = ScriptedModel(ModelTurn('not json'), echo_then('{"content": "好的"}'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions(), output_contract=OutputContract(schema))
    assert (await runner.run(started_context(goal='提取内容'))).output == {'content': '好的'}


async def test_a_json_envelope_behind_the_context_is_opened():
    model = ScriptedModel(echo_then('{"content": "答案在这里"}'))
    out = await AgentLoopRunner(model, ToolRegistry(), LoopOptions()).run(started_context(goal='回答问题'))
    assert out.content == '答案在这里' and len(model.requests) == 1


async def test_citations_are_checked_and_kept_without_the_context():
    ledger = SimpleNamespace(resolve=lambda text: ((), (9,)) if '[ref:9]' in text else ((), ()), valid=lambda: {1})
    model = ScriptedModel(echo_then('See [ref:9].'), echo_then('See nothing.'))
    out = await AgentLoopRunner(model, ToolRegistry(), LoopOptions(), citation_ledger=ledger).run(
        started_context(goal='q'))
    assert out.content == 'See nothing.' and out.citation_problems == ()
    # The reply kept in the conversation is the answer only.
    assert [m.content for m in model.requests[1][0][2:-1]] == ['See [ref:9].']
    # An interrupted repair delivers the previous answer, which is clean as well.
    model = ScriptedModel(echo_then('See [ref:9].'), ModelTurn(''))
    out = await AgentLoopRunner(model, ToolRegistry(), LoopOptions(), citation_ledger=ledger).run(
        started_context(goal='q'))
    assert out.content == 'See [ref:9].' and out.citation_problems == (9,)


def _registry(name, effect):
    async def invoke(args):
        return ToolOutput(True, 'x = 1')
    schema = {'type': 'object', 'properties': {'path': {'type': 'string'}}}
    registry = ToolRegistry()
    registry.register(SimpleNamespace(definition=ToolDefinition(name, name, schema, effect=effect), invoke=invoke))
    return registry


async def test_the_reminder_to_run_the_tests_still_comes():
    model = ScriptedModel(ModelTurn(tool_calls=(ToolCall('e', 'edit_file', {'path': 'a.py'}),)),
                          echo_then('done'), echo_then('done, not run'))
    runner = AgentLoopRunner(model, _registry('edit_file', 'write'), LoopOptions(remind_to_run=True))
    out = await runner.run(started_context(goal='fix a.py'))
    assert out.content == 'done, not run' and runner.unverified is True
    assert model.requests[2][0][-2].content == 'done'


def _read(call_id):
    return ModelTurn(tool_calls=(ToolCall(call_id, 'read_file', {'path': 'notes.txt'}),))


@pytest.mark.parametrize('make, first', [
    (lambda model, registry: DelegatingLoopRunner(model, registry, DelegationOptions()), ()),
    # The single loop may delegate only after it has looked around itself.
    (lambda model, registry: ExploreLoopRunner(model, registry), (_read('l0'),)),
], ids=['team', 'explore'])
async def test_a_member_report_reaches_the_lead_without_the_context(make, first):
    model = ScriptedModel(
        *first,
        ModelTurn(tool_calls=(ToolCall('l1', 'delegate', {'task': 'read notes.txt and summarize'}),)),
        _read('w1'),
        echo_then('notes say x = 1'),
        echo_then('Summary: x = 1'),
    )
    with metering(RunMeter()) as meter:
        out = await make(model, _registry('read_file', 'read')).run(started_context(goal='summarize notes'))
    assert out.content == 'Summary: x = 1' and meter.snapshot()['answer_envelope']['echo_cut'] == 2
    member_goal = json.loads(model.requests[-2][0][1].content)['active_goal']
    report = model.requests[-1][0][-1].content
    assert 'notes say x = 1' in report and 'active_goal' not in report and member_goal not in report


async def test_the_records_of_a_cut_carry_no_text():
    secret, body = 'SECRET_GOAL_TOKEN_919', 'SECRET_ANSWER_TOKEN_920'
    events = []
    model = ScriptedModel(echo_then(body))
    with using_hooks(HookSet((SimpleNamespace(observe=events.append),))), metering(RunMeter()) as meter:
        await AgentLoopRunner(model, ToolRegistry(), LoopOptions()).run(started_context(goal=secret))
    assert [e for e in events if e.get('type') == 'answer_envelope'] == [
        {'type': 'answer_envelope', 'result': 'echo_cut', 'parent_id': None}]
    recorded = json.dumps([events, meter.snapshot()], default=str)
    assert secret not in recorded and body not in recorded

    records = [
        {'type': 'audit', 'version': 2, 'trace': True, 'events': 0, 'dropped': 0},
        {'t': 0.0, 'type': 'task_start', 'task_id': 'abcdef12', 'span_id': 'T', 'parent_id': None},
        {'t': 0.1, 'type': 'answer_envelope', 'result': 'echo_cut', 'parent_id': 'T'},
    ]
    assert '外壳：去掉回声' in render_text(build_trace(records))
