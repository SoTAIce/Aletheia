"""A reply cut at the output limit is continued or split instead of failing the task (D-135)."""

import json
import logging
from types import SimpleNamespace as N

import pytest

from app.agent.agent_loop import AgentLoopRunner, LOOP_STEP, LoopOptions
from app.agent.delegation import DelegatingLoopRunner, DelegationOptions, ExploreLoopRunner
from app.agent.loop_run import LoopRun
from app.agent.notices import NOTICES, answer_notices
from app.agent.openai_compatible_tool_calling_model import OpenAICompatibleToolCallingModel
from app.agent.output_contract import OutputContract
from app.agent.output_limit import CONTINUE, MAX_REPAIRS, MAX_RUN_REPAIRS, join
from app.agent.run_limits import RunLimits
from app.agent.run_meter import RunMeter, metering
from app.agent.runtime import FAILURE_MESSAGES
from app.agent.step_models import ToolDefinition, ToolOutput
from app.agent.team.diagnostics import failure_details
from app.agent.tool_calling_model import ModelOutputLimitError
from app.models.run_state import RunMemory, RunState
from app.services.request_fitter import ContextBudgetError
from app.tools.tool_registry import ToolRegistry

SECRET = 'PARTIAL-SECRET-TEXT'


def reply(text=None, finish='stop', calls=(), tokens=50):
    """One provider response, as the OpenAI client returns it."""
    calls = [N(type='function', id=f'c{len(args)}-{i}-{name}', function=N(name=name, arguments=args))
             for i, (name, args) in enumerate(calls)] or None
    message = N(role='assistant', content=text, tool_calls=calls, refusal=None, function_call=None)
    return N(model='m', choices=[N(finish_reason=finish, message=message)],
             usage=N(prompt_tokens=2_000, completion_tokens=tokens, total_tokens=2_000 + tokens,
                     prompt_tokens_details=None, completion_tokens_details=None))


def cut(text=None, calls=()):
    return reply(text, 'length', calls)


def write(path='a.py', content='x'):
    return ('write_file', json.dumps({'path': path, 'content': content}))


class Provider:
    def __init__(self, *replies):
        self.replies, self.sent = list(replies), []
        self.chat = N(completions=N(create=self.create))

    async def create(self, **request):
        self.sent.append(json.loads(json.dumps(request)))
        return self.replies.pop(0)


def model_for(provider):
    return OpenAICompatibleToolCallingModel(provider, 'm', max_output_tokens=300, max_retries=0)


class Run:
    """The real adapter, loop and LoopRun on a scripted provider."""

    def __init__(self, *replies, make=None, tools=('read_file', 'write_file', 'edit_file'), **loop):
        self.done, self.provider, self.events = [], Provider(*replies), []
        registry = ToolRegistry()
        schema = {'type': 'object', 'properties': {'path': {'type': 'string'}, 'content': {'type': 'string'}}}
        for name in tools:
            async def invoke(args, name=name):
                self.done.append((name, args.get('path'), args.get('content')))
                return ToolOutput(True, 'done')
            effect = 'read' if name == 'read_file' else 'write'
            registry.register(N(definition=ToolDefinition(name, name, schema, effect=effect), invoke=invoke))
        options = loop.pop('options', None) or LoopOptions(remind_to_run=False)
        make = make or (lambda deps: AgentLoopRunner(deps.model, deps.tool_registry, options, deps.context_manager, **loop))
        self.memory = RunMemory(RunState('u', 'write a long module'))
        self.run = LoopRun(self.memory, model_for(self.provider), registry, runner_factory=make,
                           step_description=LOOP_STEP)

    async def result(self):
        self.outcome = await self.run.run()
        return self.outcome

    def messages(self, index=-1):
        return self.provider.sent[index]['messages']


def codes(result):
    return [n['code'] for n in result.usage.get('notices', ()) if n['code'] != 'provider']


# ---- an answer cut half way ----

async def test_a_cut_answer_is_continued_and_joined():
    run = Run(cut('def f():\n    return'), reply(' 1\n'))
    result = await run.result()
    assert result.status.value == 'completed' and result.content == 'def f():\n    return 1'
    assert codes(result) == ['long_reply.joined'] and result.usage['long_reply'] == 'joined'
    assert run.messages()[-2:] == [{'role': 'assistant', 'content': 'def f():\n    return'},
                                   {'role': 'system', 'content': CONTINUE}]
    assert run.provider.sent[0].get('tool_choice') != 'none' and run.provider.sent[1]['tool_choice'] == 'none'


async def test_an_answer_that_never_ends_is_delivered_flagged():
    run = Run(cut('one '), cut('two '), cut('three'), reply('not asked for'))
    result = await run.result()
    assert result.status.value == 'completed' and result.content == 'one two three'
    assert codes(result) == ['long_reply.unfinished'] and len(run.provider.sent) == MAX_REPAIRS + 1


@pytest.mark.parametrize('second', [reply(None), reply(None, 'tool_calls', [write()]),
                                    reply(None, 'stop', [('write_file', '{"path": "a')])])
async def test_a_continuation_without_text_ends_the_answer(second):
    run = Run(cut('the first part'), second)
    result = await run.result()
    assert result.content == 'the first part' and codes(result) == ['long_reply.unfinished']
    assert run.done == []                                          # tools were withheld


async def test_a_continuation_that_does_not_fit_the_window_ends_the_answer():
    def make(deps):
        runner = AgentLoopRunner(deps.model, deps.tool_registry)
        generate = runner._model.generate

        async def fitted(messages, tools):
            if len(messages) > 2:
                raise ContextBudgetError('Required context exceeds configured token budget')
            return await generate(messages, tools)
        runner._model = N(generate=fitted)
        return runner
    result = await Run(cut('the first part'), make=make).result()
    assert result.content == 'the first part' and codes(result) == ['long_reply.unfinished']


async def test_finished_work_is_not_repeated():
    run = Run(reply(None, 'tool_calls', [('read_file', '{"path": "b"}')]), reply(None, 'tool_calls', [write()]),
              cut('It is '), reply('done.'))
    result = await run.result()
    assert result.content == 'It is done.' and [d[0] for d in run.done] == ['read_file', 'write_file']


async def test_only_the_joined_answer_stays_in_the_history():
    ledger = N(resolve=lambda text: ((), (9,)) if '[ref:9]' in text else ((), ()), valid=lambda: {1})
    run = Run(cut('See '), reply('[ref:9].'), reply('See nothing.'), citation_ledger=ledger)
    result = await run.result()
    assert result.content == 'See nothing.' and codes(result) == []       # a new, uncut answer
    history = [m['content'] for m in run.messages() if m['role'] == 'assistant']
    assert history == ['See [ref:9].'] and CONTINUE not in [m['content'] for m in run.messages()]


# The task context in front of the answer (D-148); Run's goal is fixed, so its copy can be scripted.
ECHO = json.dumps({'active_goal': 'write a long module', 'constraints': []}) + '\n\n'


@pytest.mark.parametrize('replies, content, flag', [
    ((cut(ECHO + 'one '), reply('two')), 'one two', 'joined'),
    ((cut(ECHO[:30]), reply(ECHO[30:] + 'all of it')), 'all of it', 'joined'),        # cut inside the context
    ((cut(ECHO + 'one '), cut('two '), cut('three')), 'one two three', 'unfinished'),
])
async def test_the_flag_stays_when_the_task_context_is_cut_off(replies, content, flag):
    result = await Run(*replies).result()
    assert result.content == content and codes(result) == ['long_reply.' + flag]
    assert result.usage['answer_envelope']['echo_cut'] == 1


async def test_a_whole_answer_behind_the_task_context_gets_no_flag():
    result = await Run(reply(ECHO + 'all of it')).result()
    assert result.content == 'all of it' and codes(result) == [] and 'long_reply' not in result.usage


# ---- a tool call cut half way ----

async def test_a_cut_tool_call_never_runs_and_is_split():
    # The provider may close the JSON of a cut call, so it looks complete.
    run = Run(cut(None, [write(content=SECRET)]), reply(None, 'tool_calls', [write(content='small')]), reply('Done.'))
    result = await run.result()
    assert result.content == 'Done.' and run.done == [('write_file', 'a.py', 'small')] and codes(result) == []
    note = run.messages(1)[-1]
    assert note['role'] == 'system' and 'limit of 300 tokens' in note['content'] and 'edit_file' in note['content']
    assert SECRET not in json.dumps(run.provider.sent)


async def test_the_split_note_names_only_tools_the_task_has():
    run = Run(cut(None, [write()]), reply('ok'), tools=('write_file',))
    await run.result()
    assert 'edit_file' not in run.messages()[-1]['content']


async def test_a_tool_call_that_stays_too_long_fails_with_its_own_reason():
    run = Run(*[cut('text beside it', [write(content=SECRET)]) for _ in range(5)])
    result = await run.result()
    assert result.status.value == 'failed' and result.failure_kind == 'output_limit'
    assert result.user_message == FAILURE_MESSAGES['output_limit'] and '稍后重试' not in result.user_message
    assert run.done == [] and len(run.provider.sent) == MAX_REPAIRS + 1


async def test_a_reply_with_nothing_visible_is_asked_for_again():
    run = Run(cut(None), cut('  '), reply('Short.'))
    result = await run.result()
    assert result.content == 'Short.' and codes(result) == [] and 'shorter' in run.messages()[-1]['content']


# ---- how often: twice in a row, six times in the run (D-146) ----

def step(name='write_file', path='a.py', content='x'):
    return reply(None, 'tool_calls', [(name, json.dumps({'path': path, 'content': content}))])


def too_long():
    return cut(None, [write(content=SECRET)])


async def test_a_file_written_in_parts_may_hit_the_limit_after_every_part():
    run = Run(too_long(), step(content='1'), too_long(), step('edit_file', content='2'),
              too_long(), step('edit_file', content='3 '), reply('Done.'))
    result = await run.result()
    assert result.status.value == 'completed' and result.content == 'Done.' and codes(result) == []
    assert [d[2] for d in run.done] == ['1', '2', '3 ']              # and never the cut call


async def test_three_cut_replies_in_a_row_still_fail():
    run = Run(*[too_long() for _ in range(3)], reply('not asked for'))
    result = await run.result()
    assert result.failure_kind == 'output_limit' and len(run.provider.sent) == MAX_REPAIRS + 1
    # Progress starts a new row, which ends after as many.
    run = Run(too_long(), step(), *[too_long() for _ in range(3)], reply('not asked for'))
    result = await run.result()
    assert result.failure_kind == 'output_limit' and len(run.provider.sent) == 5 and len(run.done) == 1


@pytest.mark.parametrize('between', ['read', 'todo', 'failed write'])
async def test_only_a_successful_change_counts_as_progress(between):
    def other(n):
        if between == 'todo':
            items = [{'content': 'x' * n, 'status': 'pending'}]
            return reply(None, 'tool_calls', [('todo', json.dumps({'items': items}))])
        return step('read_file' if between == 'read' else 'write_file', 'b' * n)
    run = Run(too_long(), other(1), too_long(), other(2), too_long(), reply('not asked for'))
    if between == 'failed write':
        async def refuse(args):
            run.done.append('refused')
            return ToolOutput(False, '', error='refused')
        run.run._registry.get('write_file').invoke = refuse
    result = await run.result()
    assert result.status.value == 'failed' and result.failure_kind == 'output_limit'
    assert len(run.provider.sent) == 5 and len(run.done) == (0 if between == 'todo' else 2)


async def test_progress_does_not_lift_the_limit_of_the_run():
    parts = [turn for n in range(1, 9) for turn in (too_long(), step(content='x' * n))]
    run = Run(*parts, reply('not asked for'))
    result = await run.result()
    assert result.status.value == 'failed' and result.failure_kind == 'output_limit'
    assert MAX_RUN_REPAIRS == 6 and len(run.done) == 6 and len(run.provider.sent) == 13


async def test_a_long_answer_after_a_file_written_in_parts_is_continued():
    written = (too_long(), step(content='1'), too_long(), step(content='22'))
    run = Run(*written, cut('one '), cut('two '), reply('three'))
    result = await run.result()
    assert result.content == 'one two three' and codes(result) == ['long_reply.joined']
    # With five repairs used, only one is left for the answer.
    more = [turn for n in range(3, 6) for turn in (too_long(), step(content='3' * n))]
    run = Run(*written, *more, cut('one '), cut('two '), reply('not asked for'))
    result = await run.result()
    assert result.content == 'one two' and codes(result) == ['long_reply.unfinished'] and len(run.done) == 5


# ---- with the other repairs and limits ----

async def test_a_cut_reply_during_citation_repair_delivers_the_flagged_answer():
    ledger = N(resolve=lambda text: ((), (9,)), valid=lambda: {1})
    run = Run(reply('See [ref:9].'), cut('See'), citation_ledger=ledger)
    result = await run.result()
    assert result.content == 'See [ref:9].' and result.citation_problems == (9,) and codes(result) == []


async def test_an_unfinished_document_never_passes_the_output_contract():
    contract = OutputContract({'type': 'object', 'required': ['a'], 'properties': {'a': {'type': 'string'}}})
    joined = await Run(cut('{"a": "x'), reply('y"}'), output_contract=contract).result()
    assert joined.output == {'a': 'xy'}
    run = Run(cut('{"a": "x'), cut('x'), cut('x'), cut('{"a": '), output_contract=contract)
    result = await run.result()
    assert result.status.value == 'failed' and result.failure_kind == 'output_limit' and result.output is None


async def test_the_budget_is_checked_before_a_continuation():
    run = Run(cut('part'), reply('never sent'))
    with metering(RunMeter(max_total_tokens=1000)):
        result = await run.result()
    assert result.failure_kind == 'budget' and len(run.provider.sent) == 1


async def test_the_flag_reaches_the_user_from_delegate_and_team_runs():
    def explorer(deps):
        return ExploreLoopRunner(deps.model, deps.tool_registry)

    def team_lead(deps):
        return DelegatingLoopRunner(deps.model, deps.tool_registry, DelegationOptions())
    explore = await Run(cut('a '), reply('b'), make=explorer).result()
    team = await Run(cut('a '), reply('b'), make=team_lead).result()
    assert codes(explore) == codes(team) == ['long_reply.joined'] and team.content == 'a b'


async def test_a_team_member_goes_on_after_a_cut_reply():
    options = DelegationOptions(allowed_tools=frozenset({'read_file', 'write_file'}))
    brief = json.dumps({'task': 'write a.py', 'tools': ['write_file']})
    run = Run(reply(None, 'tool_calls', [('delegate', brief)]), cut(None, [write(content='long')]),
              reply(None, 'tool_calls', [write()]), reply('written'), reply('All done.'),
              make=lambda d: DelegatingLoopRunner(d.model, d.tool_registry, options))
    result = await run.result()
    assert result.content == 'All done.'
    assert run.done == [('write_file', 'a.py', 'x')]


# ---- the partial text stays private ----

async def test_the_partial_text_is_in_no_message_log_or_record(caplog):
    caplog.set_level(logging.DEBUG)
    error = ModelOutputLimitError(partial_text=SECRET, output_token_limit=300)
    assert error.partial_text == SECRET and SECRET not in str(error) + repr(error) + json.dumps(failure_details(error))
    assert ModelOutputLimitError(partial_text=SECRET, had_calls=True).partial_text is None
    assert ModelOutputLimitError(tool_name='no such <name>').tool_name is None
    run = Run(*[cut(None, [('write_file', '{"content": "' + SECRET)]) for _ in range(3)])
    result = await run.result()
    assert SECRET not in result.content + repr(result.step_log) + repr(run.memory.task_state) + caplog.text


# ---- joining ----

LINE = '    return self.value  # the current value\n'


@pytest.mark.parametrize('first, second, whole', [
    ('def f():\n    ', 'return 1\n', 'def f():\n    return 1\n'),
    ('a\n' + LINE, LINE + 'b\n', 'a\n' + LINE + 'b\n'),            # the model repeated the last line
    ('x = 1\n', 'x = 1\ny = 2\n', 'x = 1\nx = 1\ny = 2\n'),        # too short to call a repeat
    ('<table>' + LINE * 3, LINE * 2 + 'end', '<table>' + LINE * 5 + 'end'),     # rows that repeat by themselves
    ('', 'all', 'all'), ('all', '', 'all')])
def test_parts_are_joined_exactly(first, second, whole):
    assert join(first, second) == whole


def test_the_limit_is_shown_and_the_notes_are_host_text():
    rows = {name: value for _, name, value in RunLimits.current().rows()}
    assert rows['单次输出上限（CONTEXT_OUTPUT_TOKENS）'].endswith(' 令牌') and rows['写到输出上限后最多补救'] == '连续 2 次，整次运行 6 次'
    assert answer_notices({'long_reply': 'joined'}) == [{'code': 'long_reply.joined', 'text': NOTICES['long_reply.joined']}]
    assert answer_notices({'long_reply': 'other'}) == answer_notices({'long_reply': True}) == []
