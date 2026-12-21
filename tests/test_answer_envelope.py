"""Final answer JSON envelope handling: unwrap single-field, retry hollow, remind multi-field (D-115)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

from app.agent.agent_loop import AgentLoopRunner, LoopOptions
from app.agent.answer_repairs import answer_envelope as _answer_envelope
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions
from app.agent.hooks import HookSet, using_hooks
from app.agent.loop_run import LoopRun
from app.agent.output_contract import OutputContract
from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import ModelTurn, StepOutcome, SystemMessage, ToolCall, ToolDefinition, ToolOutput
from app.agent.trace_view import build_trace, render_text
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.schemas.rag import RetrievedDocument
from app.services.rag_context_builder import ContextBuilder
from app.tools.current_time_tool import CurrentTimeTool
from app.tools.knowledge_registry_tool import KnowledgeRegistryTool
from app.tools.tool_registry import ToolRegistry
from loop_fakes import started_context


class ScriptedModel:
    def __init__(self, *turns: ModelTurn) -> None:
        self._turns = list(turns)
        self.requests: list[tuple[tuple, object]] = []

    async def generate(self, messages, tools=()):
        self.requests.append((tuple(messages), tools))
        return self._turns.pop(0)


# ---- 1. Classification table ----

@pytest.mark.parametrize('raw, expected', [
    ('好的', ('plain', None)),
    ('{"content":"好的"}', ('single', '好的')),
    ('{"answer": "  x  "}', ('single', 'x')),
    ('```json\n{"text":"x"}\n```', ('single', 'x')),
    ('```\n{"response":"y"}\n```', ('single', 'y')),
    ('前言 {"a":"b"}', ('plain', None)),
    ('[1,2]', ('plain', None)),
    ('{}', ('hollow', None)),
    ('{"oops":""}', ('hollow', None)),
    ('{"a":{"b":null}}', ('hollow', None)),
    ('{"a":[]}', ('hollow', None)),
    ('{"a":true}', ('hollow', None)),
    ('{"a":0}', ('other', None)),
    ('{"answer":"x","confidence":0.9}', ('other', None)),
    ('{"a":1}', ('other', None)),
    ('{not json', ('plain', None)),
])
def test_answer_envelope_classification(raw, expected):
    assert _answer_envelope(raw) == expected


# ---- 2. Single-field unwrap ----

async def test_single_field_envelope_unwraps_without_extra_model_call():
    model = ScriptedModel(ModelTurn('{"content":"好的"}'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='回答问题'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == '好的'
    assert len(model.requests) == 1
    assert runner.format_repair_count == 0
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 1, 'hollow': 0, 'reminded': 0}


# ---- 3. Hollow envelope ----

async def test_hollow_envelope_retries_and_accepts_plain_text():
    model = ScriptedModel(ModelTurn('{}'), ModelTurn('最终答案'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='回答问题'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == '最终答案'
    assert len(model.requests) == 2
    assert runner.format_repair_count == 1
    reminder = model.requests[1][0][-1]
    assert isinstance(reminder, SystemMessage)
    assert reminder.content == (
        'HOST: your reply was an empty JSON object. Reply with the final answer as plain text, not JSON.'
    )
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 1, 'reminded': 0}


async def test_three_hollow_envelopes_fail_same_as_empty_replies():
    empty_model = ScriptedModel(ModelTurn(''), ModelTurn('  '), ModelTurn(''))
    empty_res = await LoopRun(
        RunMemory(RunState('u1', '回答问题')), empty_model, ToolRegistry(),
        runner_factory=lambda d: AgentLoopRunner(d.model, d.tool_registry, LoopOptions()),
        step_description='step',
    ).run()

    hollow_model = ScriptedModel(ModelTurn('{}'), ModelTurn('{"oops":""}'), ModelTurn('{"a":{"b":null}}'))
    hollow_res = await LoopRun(
        RunMemory(RunState('u1', '回答问题')), hollow_model, ToolRegistry(),
        runner_factory=lambda d: AgentLoopRunner(d.model, d.tool_registry, LoopOptions()),
        step_description='step',
    ).run()

    assert hollow_res.status is TaskStatus.FAILED
    assert hollow_res.failure_kind == empty_res.failure_kind
    assert hollow_res.user_message == empty_res.user_message
    assert len(hollow_model.requests) == 3
    assert hollow_res.usage['answer_envelope'] == {'unwrapped': 0, 'hollow': 3, 'reminded': 0}


# ---- 4. Multi-field ('other') envelope ----

async def test_multi_field_reminds_once_then_accepts_second_multi_field():
    payload = '{"answer":"x","confidence":0.9}'
    model = ScriptedModel(ModelTurn(payload), ModelTurn(payload))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='回答问题'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == payload
    assert len(model.requests) == 2
    assert runner.format_repair_count == 1
    reminder = model.requests[1][0][-1]
    assert isinstance(reminder, SystemMessage)
    assert reminder.content == 'HOST: reply with the final answer as plain text, not wrapped in JSON.'
    # Kept and flagged since D-125 (tests/test_json_answer_flag.py).
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 1, 'kept': 1}


async def test_multi_field_reminder_still_unwraps_second_single_field():
    model = ScriptedModel(
        ModelTurn('{"answer":"x","confidence":0.9}'),
        ModelTurn('{"final":"plain text"}'),
    )
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='回答问题'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == 'plain text'
    assert len(model.requests) == 2
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 1, 'hollow': 0, 'reminded': 1}


# ---- 5. Skip conditions ----

async def test_output_contract_skips_envelope_check():
    schema = {
        'type': 'object',
        'properties': {'content': {'type': 'string'}},
        'required': ['content'],
        'additionalProperties': False,
    }
    model = ScriptedModel(ModelTurn('{"content":"好的"}'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions(), output_contract=OutputContract(schema))
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='提取内容'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == '{"content":"好的"}'
    assert out.output == {'content': '好的'}
    assert 'answer_envelope' not in meter.snapshot()


@pytest.mark.parametrize('reply', ['{"content":"好的"}', '{}'])
async def test_goal_mentioning_json_skips_envelope_check(reply):
    model = ScriptedModel(ModelTurn(reply))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='输出一个 JSON 对象'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == reply
    assert len(model.requests) == 1
    assert 'answer_envelope' not in meter.snapshot()


@pytest.mark.parametrize('reply', ['{"content":"好的"}', '{}'])
async def test_constraint_mentioning_json_skips_envelope_check(reply):
    memory = RunMemory(RunState('u1', '总结结果'))
    memory.task_state.add_constraint('请返回 json 格式')
    model = ScriptedModel(ModelTurn(reply))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(memory))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == reply
    assert len(model.requests) == 1
    assert 'answer_envelope' not in meter.snapshot()


# ---- 6. Ordering with D-107 & non-json counterparts ----

async def test_tool_args_json_still_triggers_d107_before_envelope():
    registry = ToolRegistry()
    registry.register(CurrentTimeTool())
    model = ScriptedModel(
        ModelTurn('{"timezone":"UTC"}'),
        ModelTurn(None, (ToolCall('c1', 'get_current_time', {'timezone': 'UTC'}),)),
        ModelTurn('It is UTC.'),
    )
    runner = AgentLoopRunner(model, registry, LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='what time is it in UTC'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == 'It is UTC.'
    reminder = model.requests[1][0][-1]
    assert isinstance(reminder, SystemMessage)
    assert reminder.content == (
        'HOST: your reply looks like the arguments of tool get_current_time. '
        'Call the tool, or reply with the final answer.'
    )
    assert 'answer_envelope' not in meter.snapshot()


async def test_d107_non_matching_replies_without_json_goal_hit_d115():
    # Extra key (multi-field): reminded once, second reply accepted.
    registry = ToolRegistry()
    registry.register(CurrentTimeTool())
    m1 = ScriptedModel(ModelTurn('{"timezone":"UTC","note":"x"}'), ModelTurn('plain extra'))
    r1 = AgentLoopRunner(m1, registry, LoopOptions())
    with metering(RunMeter()) as meter1:
        out1 = await r1.run(started_context(goal='extra'))
    assert out1.content == 'plain extra'
    assert len(m1.requests) == 2
    assert meter1.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 1}

    # Control-tool-like single string: unwrapped to 'which one?'.
    empty_reg = ToolRegistry()
    m2 = ScriptedModel(ModelTurn('{"question":"which one?"}'))
    r2 = AgentLoopRunner(m2, empty_reg, LoopOptions(), allow_ask_user=True)
    with metering(RunMeter()) as meter2:
        out2 = await r2.run(started_context(goal='ctrl'))
    assert out2.content == 'which one?'
    assert len(m2.requests) == 1
    assert meter2.snapshot()['answer_envelope'] == {'unwrapped': 1, 'hollow': 0, 'reminded': 0}

    # Todo-like empty list: treated as hollow.
    m3 = ScriptedModel(ModelTurn('{"items":[]}'), ModelTurn('done'))
    r3 = AgentLoopRunner(m3, empty_reg, LoopOptions(), allow_ask_user=False)
    with metering(RunMeter()) as meter3:
        out3 = await r3.run(started_context(goal='todo-only'))
    assert out3.content == 'done'
    assert len(m3.requests) == 2
    assert meter3.snapshot()['answer_envelope'] == {'unwrapped': 0, 'hollow': 1, 'reminded': 0}


# ---- 7. Citations after unwrapping ----

async def test_unwrapped_single_field_still_runs_citation_check():
    memory = RunMemory(RunState('u1', 'check rules'))
    doc = Document(
        page_content='Important rule text.',
        metadata={'_file_name': 'spec.md', '_source': 'docs/spec.md', 'h1': 'Rules', 'start_line': 1, 'end_line': 5},
    )

    async def fake_search(query, history):
        built = ContextBuilder(token_budget=4000).build([RetrievedDocument(document=doc, distance=0.1)], final_top_k=1)
        return built.context, {
            'status': 'ok', 'documents': built.selected_documents, 'error': None,
            'trace': None, 'citations': built.citations,
        }

    registry = ToolRegistry()
    registry.register(KnowledgeRegistryTool(memory, search=fake_search))
    model = ScriptedModel(
        ModelTurn(tool_calls=(ToolCall('c1', 'retrieve_knowledge', {'query': 'rules'}),)),
        ModelTurn('{"answer": "According to spec [ref:1]."}'),
    )
    runner = AgentLoopRunner(model, registry, LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(memory))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == 'According to spec [ref:1].'
    assert [c['ref'] for c in out.citations] == [1]
    assert out.citation_problems == ()
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 1, 'hollow': 0, 'reminded': 0}


# ---- 8. Team lead and member ----

async def test_team_member_and_lead_envelopes_are_both_unwrapped():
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
        ModelTurn('{"answer": "notes say x = 1"}'),
        ModelTurn('{"final": "Summary: x = 1"}'),
    )
    runner = DelegatingLoopRunner(model, registry, DelegationOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='summarize notes'))
    assert out.outcome is StepOutcome.SUCCEEDED
    assert out.content == 'Summary: x = 1'
    # Lead sees the member's unwrapped text in the delegate tool reply.
    lead_tool_msg = model.requests[-1][0][-1].content
    assert 'notes say x = 1' in lead_tool_msg
    assert '{"answer"' not in lead_tool_msg
    assert meter.snapshot()['answer_envelope'] == {'unwrapped': 2, 'hollow': 0, 'reminded': 0}


# ---- 9. Trace, D-033, and absence when no envelope ----

async def test_envelope_event_trace_view_and_no_secret_leak():
    secret = 'SECRET_REPLY_TOKEN_777'
    model = ScriptedModel(ModelTurn(json.dumps({'content': secret})))
    events = []
    observer = SimpleNamespace(observe=events.append)
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with using_hooks(HookSet((observer,))):
        out = await runner.run(started_context(goal='answer'))
    assert out.content == secret
    env_events = [e for e in events if e.get('type') == 'answer_envelope']
    assert env_events == [{'type': 'answer_envelope', 'result': 'unwrapped', 'parent_id': None}]
    assert set(env_events[0]) == {'type', 'result', 'parent_id'}
    assert secret not in json.dumps(events)

    header = {'type': 'audit', 'version': 2, 'trace': True, 'events': 0, 'dropped': 0}
    records = [
        header,
        {'t': 0.0, 'type': 'task_start', 'task_id': 'abcdef12', 'span_id': 'T', 'parent_id': None},
        {'t': 0.1, 'type': 'answer_envelope', 'result': 'hollow', 'parent_id': 'T'},
        {'t': 0.2, 'type': 'answer_envelope', 'result': 'reminded', 'parent_id': 'T'},
        {'t': 0.3, 'type': 'answer_envelope', 'result': 'unwrapped', 'parent_id': 'T'},
        {'t': 0.4, 'type': 'answer_envelope', 'result': 'unknown_kind', 'parent_id': 'T'},
    ]
    rendered = render_text(build_trace(records))
    assert '外壳：空壳' in rendered
    assert '外壳：提醒' in rendered
    assert '外壳：拆开' in rendered
    assert 'unknown_kind' not in rendered


async def test_plain_reply_omits_answer_envelope_from_usage():
    model = ScriptedModel(ModelTurn('plain answer'))
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal='answer'))
    assert out.content == 'plain answer'
    assert 'answer_envelope' not in meter.snapshot()
