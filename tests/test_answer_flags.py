"""The host's notes on an answer survive every runner that wraps the loop that wrote it (D-136)."""

import json
from types import SimpleNamespace as N

import pytest

from app.agent import notices
from app.agent.agent_loop import AgentLoopRunner, LOOP_STEP, LoopOptions
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions, ExploreLoopRunner
from app.agent.hooks import Decision, HookSet, using_hooks
from app.agent.loop_run import LoopRun
from app.agent.notices import ANSWER_FLAGS
from app.agent.step_models import ToolDefinition, ToolOutput
from app.models.run_state import RunMemory, RunState
from app.tools.tool_registry import ToolRegistry
from tests.test_output_limit import Provider, codes, cut, model_for, reply, write

JSON_ANSWER = '{"verdict": "BLOCK", "reason": "x"}'
TOOLS = frozenset({'read_file', 'write_file', 'run_tests'})


def call(name, **arguments):
    return reply(None, 'tool_calls', [(name, json.dumps(arguments))])


WRITE, RUN, READ = reply(None, 'tool_calls', [write()]), call('run_tests'), call('read_file', path='b')
DELEGATE = call('delegate', task='write a.py')


class Run:
    """The real adapter, loop and LoopRun on a scripted provider; sandbox runs pass."""

    def __init__(self, make, *replies):
        self.provider = Provider(*replies)
        self.registry = registry = ToolRegistry()
        for name in sorted(TOOLS):
            async def invoke(arguments):
                return ToolOutput(True, 'exit code 0; 1 passed')
            registry.register(N(definition=ToolDefinition(name, name, {'type': 'object', 'properties': {}}),
                                invoke=invoke))
        self.run = LoopRun(RunMemory(RunState('u', 'do it')), model_for(self.provider), registry,
                           runner_factory=make, step_description=LOOP_STEP)

    async def result(self):
        result = await self.run.run()
        assert result.status.value == 'completed', result.content
        return result

    def reports(self):
        return [json.loads(m['content']) for m in self.provider.sent[-1]['messages']
                if m['role'] == 'tool' and m['content'].startswith('{"member"')]


def loop(wrapper, **options):
    return lambda deps: wrapper(deps.model, deps.tool_registry, LoopOptions(**options), deps.context_manager)


def team(**options):
    options = DelegationOptions(allowed_tools=TOOLS, **options)
    return lambda deps: DelegatingLoopRunner(deps.model, deps.tool_registry, options, deps.context_manager)


@pytest.mark.parametrize('wrapper', [AgentLoopRunner, ExploreLoopRunner])
@pytest.mark.parametrize('options, replies, code', [
    ({'remind_to_run': True}, [WRITE, reply('done'), reply('done')], 'unverified_changes'),
    ({'max_tool_rounds': 1}, [READ, reply('half')], 'cut_short.rounds'),
    ({}, [reply(JSON_ANSWER), reply(JSON_ANSWER)], 'json_answer'),
    ({}, [cut('a '), reply('b')], 'long_reply.joined')])
async def test_the_single_loop_says_the_same_with_and_without_delegation(wrapper, options, replies, code):
    result = await Run(loop(wrapper, **options), *replies).result()
    assert codes(result) == [code]


@pytest.mark.parametrize('options, replies, code', [
    ({'max_lead_turns': 1}, [DELEGATE, reply('read it'), reply('half')], 'cut_short.rounds'),
    ({}, [reply(JSON_ANSWER), reply(JSON_ANSWER)], 'json_answer'),
    ({}, [cut('a '), reply('b')], 'long_reply.joined')])
async def test_the_leads_answer_keeps_its_flags(options, replies, code):
    assert codes(await Run(team(**options), *replies).result()) == [code]


@pytest.mark.parametrize('options, replies, answer, code', [
    ({'worker_tool_rounds': 2}, [reply('half')], 'half', 'cut_short.rounds'),
    ({}, [reply(JSON_ANSWER), reply(JSON_ANSWER)], JSON_ANSWER, 'json_answer'),
    ({}, [cut('a '), reply('b')], 'a b', 'long_reply.joined'),
    ({}, [cut('a '), cut('b '), cut('c')], 'a b c', 'long_reply.unfinished')])
async def test_a_workers_answer_that_completes_the_task_keeps_its_flags(options, replies, answer, code):
    run = Run(team(require_passing_run=True, **options), DELEGATE, WRITE, RUN, *replies, reply('the lead'))
    result = await run.result()
    assert result.content == answer and codes(result) == [code]
    assert len(run.provider.replies) >= 1                      # the lead was not asked again


async def test_a_rejected_workers_answer_leaves_no_flag_on_the_leads():
    class DenyOnce:
        name, events, denied = 'deny_once', frozenset({'before_finish'}), False

        async def check(self, event):
            if self.denied:
                return Decision(True)
            self.denied = True
            return Decision.deny('not yet')

    run = Run(team(require_passing_run=True), DELEGATE, WRITE, RUN, cut('a '), reply('b'), reply('the lead'))
    with using_hooks(HookSet((), (DenyOnce(),))):
        result = await run.result()
    assert result.content == 'the lead' and codes(result) == []


@pytest.mark.parametrize('make, replies', [
    (loop(ExploreLoopRunner), [reply('ok')]),
    (team(), [reply('ok')]),
    (team(require_passing_run=True), [DELEGATE, WRITE, RUN, reply('ok')])])
async def test_every_flag_in_the_table_passes_through_every_runner(monkeypatch, make, replies):
    # A flag added to the table later must not need forwarding code in the wrappers.
    monkeypatch.setattr(AgentLoopRunner, 'brand_new', True, raising=False)
    flags = (*ANSWER_FLAGS, ('brand_new', 'brand_new', 'brand_new'))
    monkeypatch.setattr('app.agent.loop_run.ANSWER_FLAGS', flags)
    monkeypatch.setitem(notices.NOTICES, 'brand_new', 'new')
    result = await Run(make, *replies).result()
    assert result.content == 'ok' and result.usage['brand_new'] is True


async def test_the_flags_survive_a_rebind():
    run = Run(loop(ExploreLoopRunner), cut('a '), reply('b'))
    run.run.rebind(model_for(run.provider), run.registry, context_manager=None)
    assert codes(await run.result()) == ['long_reply.joined']


# ---- what the reader of a member's report is told ----

@pytest.mark.parametrize('replies, note', [
    ([READ, reply('half')], 'the member used up its tool budget. The work or the result may be incomplete.'),
    ([cut('a '), reply('b')], 'its reply hit the output limit and was joined from several parts. '
                              'The work or the result may be incomplete.'),
    ([READ, cut('a '), cut('b '), cut('c')],
     'the member used up its tool budget; its reply hit the output limit and is unfinished. '
     'The work or the result may be incomplete.'),
    ([reply('fine')], None)])
async def test_the_lead_is_told_when_a_member_did_not_finish(replies, note):
    run = Run(team(worker_tool_rounds=1), DELEGATE, *replies, reply('the lead'))
    result = await run.result()
    [report] = run.reports()
    assert report['status'] == 'succeeded' and report.get('note') == note
    assert codes(result) == []                 # the lead answered, and may have had the work redone


async def test_the_single_loop_is_told_when_an_explorer_did_not_finish():
    run = Run(loop(ExploreLoopRunner), READ, call('delegate', task='find x', thoroughness='quick'),
              *[call('read_file', path='f' * i) for i in range(4)], reply('half'), reply('my answer'))
    result = await run.result()
    assert result.content == 'my answer' and codes(result) == []
    [report] = run.reports()
    assert report['result'] == 'half' and 'used up its tool budget' in report['note']
