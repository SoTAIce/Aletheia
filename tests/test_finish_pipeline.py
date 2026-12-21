"""Differential fixtures for the loop's finish paths (D-127, docs/finish_pipeline_plan.md section 4).

Each scenario scripts the model's replies and records what the loop did with them: the final output
or the error, the repair count and flags, the meter's counters, every hook event, and every request
the model received (its messages and whether tools could be called). The fixtures were recorded
before the finish checks were moved out of AgentLoopRunner.run; the refactor must reproduce them
exactly. Re-record only for an intended behavior change: set FINISH_GOLDEN_RECORD=1.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
from types import SimpleNamespace

import pytest

from app.agent.agent_loop import AgentLoopRunner, HostTool, HostToolResult, LoopOptions
from app.agent.citations import cited_refs
from app.agent.hooks import ALLOW, Decision, HookSet, using_hooks
from app.agent.output_contract import OutputContract
from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import ModelTurn, ToolCall, ToolDefinition, ToolOutput, ToolsShownOnly
from app.agent.tool_calling_model import ModelToolArgumentsError
from app.tools.tool_registry import ToolRegistry
from loop_fakes import started_context

GOLDEN = pathlib.Path(__file__).parent / 'fixtures' / 'finish_golden'
RECORD = os.environ.get('FINISH_GOLDEN_RECORD') == '1'

SCHEMA = {'type': 'object', 'properties': {'summary': {'type': 'string'}},
          'required': ['summary'], 'additionalProperties': False}
PASS = ToolOutput(True, 'exit code 0; 1s\n1 passed')


# ---- script pieces ----

def text(value):
    return ModelTurn(value)


def call(name, call_id='c', **arguments):
    return ModelTurn(tool_calls=(ToolCall(call_id, name, arguments or {'path': 'a.py'}),))


def bad_args():
    return ModelToolArgumentsError('invalid_json', tool_name='read_file', argument_chars=10)


ECHO = object()     # replaced by the task context sent back (D-119)


class Scripted:
    def __init__(self, turns, context):
        self.turns, self.context, self.requests = list(turns), context, []

    async def generate(self, messages, tools=()):
        self.requests.append((tuple(messages), tools))
        nxt = self.turns.pop(0)
        if nxt is ECHO:
            return ModelTurn(json.dumps({'task_id': self.context.task_id, 'active_goal': self.context.active_goal}))
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def _tool(name, effect, outputs=None):
    async def invoke(args):
        return outputs.pop(0) if outputs else ToolOutput(True, f'ok:{name}')
    schema = {'type': 'object', 'properties': {'path': {'type': 'string'}}}
    return SimpleNamespace(definition=ToolDefinition(name, name, schema, effect=effect), invoke=invoke)


class Ledger:
    """Citation ledger with only [ref:1] valid."""

    def resolve(self, value):
        refs = cited_refs(value)
        return (tuple({'ref': n} for n in refs if n == 1), tuple(n for n in refs if n != 1))

    def valid(self):
        return {1}


def _gate(*decisions):
    pending = list(decisions)

    async def check(event):
        return pending.pop(0)
    return SimpleNamespace(name='finish', events=frozenset({'before_finish'}), check=check)


# ---- scenarios: name -> (turns, config) ----

S = {
    # plain and empty replies
    'plain': ([text('answer')], {}),
    'empty_then_plain': ([text(''), text('answer')], {}),
    'empty_three_times': ([text(''), text('  '), text('')], {}),
    'echo_then_plain': ([ECHO, text('answer')], {}),
    'echo_three_times': ([ECHO, ECHO, ECHO], {}),
    'echo_then_empty_then_plain': ([ECHO, text(''), text('answer')], {}),
    # malformed tool arguments
    'bad_args_then_plain': ([bad_args(), text('answer')], {}),
    'bad_args_three_times': ([bad_args(), bad_args(), bad_args()], {}),
    # reply that looks like tool arguments (D-107)
    'tool_args_then_plain': ([text('{"path": "a.py"}'), text('answer')], {'read': True}),
    'tool_args_twice': ([text('{"path": "a.py"}'), text('{"path": "b.py"}')], {'read': True}),
    # JSON envelope (D-115, D-125)
    'envelope_single': ([text('{"content": "answer"}')], {}),
    'envelope_hollow_then_plain': ([text('{}'), text('answer')], {}),
    'envelope_hollow_three_times': ([text('{}'), text('{"a": ""}'), text('{}')], {}),
    'envelope_hollow_after_empty': ([text(''), text('{}'), text('{}')], {}),
    'envelope_other_then_plain': ([text('{"a": "x", "b": 1}'), text('answer')], {}),
    'envelope_other_kept': ([text('{"a": "x", "b": 1}'), text('{"a": "y", "b": 2}')], {}),
    'envelope_other_then_single': ([text('{"a": "x", "b": 1}'), text('{"content": "answer"}')], {}),
    'envelope_goal_mentions_json': ([text('{"a": "x", "b": 1}')], {'goal': 'reply in JSON'}),
    'envelope_skipped_with_contract': ([text('{"summary": "s"}')], {'contract': True}),
    # finish gate
    'gate_deny_then_allow': ([text('draft'), text('final')], {'gate': ('deny', 'allow')}),
    'gate_deny_twice': ([text('draft'), text('again')], {'gate': ('deny', 'deny')}),
    'gate_after_envelope_kept': ([text('{"a": "x", "b": 1}'), text('{"a": "y", "b": 2}'), text('plain')],
                                 {'gate': ('deny', 'allow')}),
    'host_answer_allowed': ([call('delegate', 'h')], {'host': 'member says', 'gate': ('allow',)}),
    'host_answer_denied_then_text': ([call('delegate', 'h'), text('final')],
                                     {'host': 'member says', 'gate': ('deny', 'allow')}),
    'host_answer_denied_twice': ([call('delegate', 'h'), text('again')],
                                 {'host': 'member says', 'gate': ('deny', 'deny')}),
    # remind to run (D-087)
    'remind_then_unverified': ([call('edit_file'), text('done'), text('done, not run')], {'remind': True}),
    'remind_then_run_passes': ([call('edit_file'), text('done'), call('run_tests', 'r'), text('verified')],
                               {'remind': True}),
    'remind_off': ([call('edit_file'), text('done')], {}),
    'remind_with_budget_spent': ([call('edit_file'), text('done')], {'remind': True, 'rounds': 1}),
    'remind_then_bad_citation': ([call('edit_file'), text('done [ref:9]'), text('done [ref:9]'), text('fixed')],
                                 {'remind': True}),
    # citations (D-098)
    'citation_valid': ([text('fact [ref:1]')], {'ledger': True}),
    'citation_repair_then_valid': ([text('fact [ref:9]'), text('fact [ref:1]')], {'ledger': True}),
    'citation_repair_then_no_refs': ([text('fact [ref:9]'), text('fact')], {'ledger': True}),
    'citation_repair_then_still_bad': ([text('fact [ref:9]'), text('fact [ref:8]')], {'ledger': True}),
    'citation_without_ledger': ([text('fact [ref:2]'), text('fact [ref:3]')], {}),
    'citation_repair_then_empty': ([text('fact [ref:9]'), text('')], {'ledger': True}),
    'citation_repair_then_echo': ([text('fact [ref:9]'), ECHO], {'ledger': True}),
    'citation_repair_then_bad_args': ([text('fact [ref:9]'), bad_args()], {'ledger': True}),
    'citation_repair_then_tool_call': ([text('fact [ref:9]'), call('read_file')], {'ledger': True, 'read': True}),
    'citation_off': ([text('fact [ref:9]')], {'check_citations': False}),
    'citation_then_envelope': ([text('{"content": "fact [ref:9]"}'), text('fact [ref:1]')], {'ledger': True}),
    # output contract (D-093)
    'contract_pass': ([text('{"summary": "s"}')], {'contract': True}),
    'contract_repair_then_pass': ([text('nope'), text('{"summary": "s"}')], {'contract': True}),
    'contract_repair_then_fail': ([text('nope'), text('still nope')], {'contract': True}),
    'contract_repair_then_tool_call': ([text('nope'), call('read_file')], {'contract': True, 'read': True}),
    'contract_repair_then_empty': ([text('nope'), text('')], {'contract': True}),
    'contract_repair_then_bad_args': ([text('nope'), bad_args()], {'contract': True}),
    'citation_and_contract': ([text('nope [ref:9]'), text('nope [ref:1]'), text('{"summary": "s [ref:1]"}')],
                              {'contract': True, 'ledger': True}),
    'citation_flagged_then_contract_pass': ([text('{"summary": "s [ref:9]"}'), text('')],
                                            {'contract': True, 'ledger': True}),
    'citation_flagged_then_contract_repair': ([text('x [ref:9]'), text(''), text('{"summary": "s"}')],
                                              {'contract': True, 'ledger': True}),
    'citation_flagged_bad_args_then_contract_repair': ([text('x [ref:9]'), bad_args(), text('{"summary": "s"}')],
                                                       {'contract': True, 'ledger': True}),
    'citation_flagged_tool_call_then_contract_repair': ([text('x [ref:9]'), call('read_file'), text('{"summary": "s"}')],
                                                        {'contract': True, 'ledger': True, 'read': True}),
    'citation_flagged_tool_call_contract_pass': ([text('{"summary": "s [ref:9]"}'), call('read_file')],
                                                 {'contract': True, 'ledger': True, 'read': True}),
    # tool budget (D-123)
    'budget_wrap_up_then_answer': ([call('read_file', 'a'), call('read_file', 'b'), text('partial')],
                                   {'read': True, 'rounds': 1}),
    'budget_wrap_up_ignored': ([call('read_file', 'a'), call('read_file', 'b'), call('read_file', 'c')],
                               {'read': True, 'rounds': 1}),
    'budget_answer_needs_repair': ([call('read_file', 'a'), text(''), text('partial')], {'read': True, 'rounds': 1}),
    'budget_then_tool_args': ([call('read_file', 'a'), text('{"path": "a.py"}')], {'read': True, 'rounds': 1}),
}


# ---- recording ----

def _plain(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        data = {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
        return {'_': type(value).__name__, **data}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_plain(v) for v in value]
        return sorted(items, key=repr) if isinstance(value, (set, frozenset)) else items
    if hasattr(value, 'value') and type(value).__module__.startswith('app.') and hasattr(type(value), '__members__'):
        return value.value
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _request(messages, tools):
    shown = [{'_': type(m).__name__, 'content': '<context>' if type(m).__name__ == 'UserMessage' else m.content,
              **({'tool_calls': _plain(m.tool_calls)} if hasattr(m, 'tool_calls') else {}),
              **({'call_id': m.call_id} if hasattr(m, 'call_id') else {})}
             for m in messages[1:]]          # the system prompt is the same for every scenario
    return {'messages': shown, 'tools_shown_only': isinstance(tools, ToolsShownOnly),
            'tools': [t.name for t in tools]}


async def _run(turns, config):
    registry = ToolRegistry()
    if config.get('read'):
        registry.register(_tool('read_file', 'read'))
    if config.get('remind') or 'remind_off' in config.get('_name', ''):
        registry.register(_tool('edit_file', 'write'))
        registry.register(_tool('run_tests', 'run', [PASS]))
    options = LoopOptions(remind_to_run=bool(config.get('remind')),
                          **({'max_tool_rounds': config['rounds']} if 'rounds' in config else {}))
    host_tools = ()
    if 'host' in config:
        async def delegate(arguments):
            return HostToolResult('report', answer=config['host'])
        host_tools = (HostTool(ToolDefinition('delegate', 'delegate', {'type': 'object'}), delegate),)
    context = started_context(goal=config.get('goal', 'answer the question'))
    model = Scripted(turns, context)
    runner = AgentLoopRunner(model, registry, options, host_tools=host_tools,
                             output_contract=OutputContract(SCHEMA) if config.get('contract') else None,
                             citation_ledger=Ledger() if config.get('ledger') else None,
                             check_citations=config.get('check_citations', True))
    gates = ()
    if 'gate' in config:
        gates = (_gate(*[ALLOW if d == 'allow' else Decision.deny('run the tests first') for d in config['gate']]),)
    events = []
    record = {}
    with metering(RunMeter()) as meter, using_hooks(HookSet([SimpleNamespace(observe=events.append)], gates)):
        try:
            out = await runner.run(context)
            record['output'] = {'content': out.content, 'outcome': _plain(out.outcome), 'reason': out.reason,
                                'output': _plain(out.output), 'citations': _plain(out.citations),
                                'citation_problems': list(out.citation_problems),
                                'tool_calls': [c.call_id for c in out.tool_calls]}
        except Exception as exc:       # the error is part of the recorded behavior
            record['error'] = {'type': type(exc).__name__, 'message': getattr(exc, 'message', str(exc))}
    usage = meter.snapshot()
    record['runner'] = {'format_repair_count': runner.format_repair_count, 'unverified': runner.unverified,
                        'cut_short': runner.cut_short, 'json_answer': runner.json_answer,
                        'unused_turns': len(model.turns)}
    record['usage'] = {k: _plain(usage[k]) for k in ('answer_envelope', 'contract', 'stall') if k in usage}
    record['events'] = [_plain({k: v for k, v in e.items() if k != 'parent_id'}) for e in events]
    record['requests'] = [_request(m, t) for m, t in model.requests]
    dumped = json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True)
    return json.loads(dumped.replace(context.task_id, '<task>'))


@pytest.mark.parametrize('name', sorted(S))
async def test_finish_path_matches_recording(name):
    turns, config = S[name]
    record = await _run(list(turns), {**config, '_name': name})
    path = GOLDEN / f'{name}.json'
    if RECORD:
        GOLDEN.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, ensure_ascii=False, indent=1, sort_keys=True) + '\n',
                        encoding='utf-8', newline='\n')
        return
    assert path.is_file(), f'no recording for {name}; record with FINISH_GOLDEN_RECORD=1'
    assert record == json.loads(path.read_text(encoding='utf-8'))


def test_every_recording_has_a_scenario():
    if RECORD:
        return
    assert sorted(p.stem for p in GOLDEN.glob('*.json')) == sorted(S)


# ---- a second rejection by the finish gate ends the run as 'rejected' (D-127) ----

async def test_second_finish_rejection_fails_the_run_as_rejected():
    from app.agent.agent_loop import LOOP_STEP
    from app.agent.loop_run import LoopRun
    from app.agent.runtime import FAILURE_MESSAGES
    from app.models.run_state import RunMemory, RunState
    from app.models.taskstate import TaskStatus

    model = Scripted([text('draft'), text('again')], None)
    run = LoopRun(RunMemory(RunState('user', 'answer the question')), model, ToolRegistry(),
                  runner_factory=lambda deps: AgentLoopRunner(deps.model, deps.tool_registry),
                  step_description=LOOP_STEP)
    gate = _gate(Decision.deny('run the tests first'), Decision.deny('run the tests first'))
    with using_hooks(HookSet((), (gate,))):
        result = await run.run()
    assert result.status is TaskStatus.FAILED
    assert result.failure_kind == 'rejected'
    assert result.user_message == FAILURE_MESSAGES['rejected']
    assert result.content.startswith('StepFinishRejectedError')
