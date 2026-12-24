"""provider-state-001: what the provider did to a request, from its usage report (docs/provider_state_plan.md)."""

import json
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

from app.agent import provider_state as ps
from app.agent.openai_compatible_tool_calling_model import OpenAICompatibleToolCallingModel
from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import ToolDefinition, ToolsShownOnly, UserMessage
from app.services.rag_context_builder import ContextBuilder


@pytest.mark.parametrize('value, state', [
    (None, 'unknown'), (0.0, 'dropped'), (0.69, 'dropped'), (0.7, 'plain'), (0.78, 'plain'), (1.49, 'plain'),
    (1.5, 'padded'), (3.99, 'padded'), (4.0, 'heavy'), (7.2, 'heavy')])
def test_bands(value, state):
    assert ps.band(value) == state


def test_ratio_needs_both_numbers():
    assert ps.ratio(20160, 2827) == 7.13
    assert ps.ratio(None, 2827) is None and ps.ratio(100, None) is None and ps.ratio(100, 0) is None
    assert ps.ratio(True, 10) is None and ps.ratio(-1, 10) is None


@pytest.mark.parametrize('asked, got, different', [
    ('gpt-5.6-luna', 'gpt-6.1-sol', True), ('gpt-4o', 'gpt-4o-2024-08-06', False), ('qwen-max', 'qwen-max', False),
    ('GPT-4o', 'gpt-4o', False), ('deepseek-chat', 'deepseek/deepseek-chat', False), ('m', None, False),
    # Documented limit: gpt-4o-mini starts with "gpt-4o-", so it reads as a version of gpt-4o.
    (None, 'm', False), ('gpt-4o', 'gpt-4o-mini', False)])
def test_model_names(asked, got, different):
    # A dated or provider-prefixed name of the same model is not a mismatch.
    assert ps.different_model(asked, got) is different


def test_summary_uses_the_first_call_and_flags_drops_and_mismatches():
    s = ps.summary([7.13, 7.3], ['gpt-5.6-luna'] * 2, ['gpt-5.6-luna'] * 2)
    assert (s['state'], s['states'], s['anomaly'], s['notice']) == ('heavy', ['heavy'], False, None)
    s = ps.summary([2.36, 1.3], ['m', 'm'], ['m', 'm'])
    assert (s['state'], s['states'], s['anomaly']) == ('padded', ['padded', 'plain'], False)
    s = ps.summary([0.55], ['m'], ['m'])
    assert s['anomaly'] and '少于本机发出的内容' in s['notice'] and '模型' not in s['notice']
    s = ps.summary([7.1], ['gpt-5.6-luna'], ['gpt-6.1-sol'])
    assert s['model_mismatch'] and '请求的是 gpt-5.6-luna，服务商用 gpt-6.1-sol 回答' in s['notice']
    empty = ps.summary([], [], [])
    assert (empty['state'], empty['anomaly'], empty['notice']) == ('unknown', False, None)


def test_the_meter_reports_the_provider_state_beside_the_old_fields():
    meter = RunMeter()
    meter.record(SimpleNamespace(prompt_tokens=20160, completion_tokens=50), None, 'gpt-6.1-sol', 2827, 'gpt-5.6-luna')
    meter.record(None, 1.0, None, 3000, 'gpt-5.6-luna')                  # failed call: no usage
    snap = meter.snapshot()
    assert snap['calls'][0] == {'prompt': 20160, 'cached': None, 'completion': 50, 'shared_prefix': None, 'purpose': 'step'}
    assert snap['provider']['ratios'] == [7.13, None]
    assert snap['provider']['states'] == ['heavy', 'unknown'] and snap['provider']['model_mismatch'] is True
    assert RunMeter().snapshot()['provider']['state'] == 'unknown'
    # Old callers that pass no estimate still work.
    meter = RunMeter()
    meter.record(SimpleNamespace(prompt_tokens=10, completion_tokens=1))
    assert meter.snapshot()['provider']['state'] == 'unknown'


async def test_the_adapter_records_its_own_estimate_and_the_requested_model():
    def respond(request):
        return httpx.Response(200, json=ChatCompletion(
            id='t', created=0, model='gpt-6.1-sol', object='chat.completion',
            choices=[{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': 'ok'}}],
            usage={'prompt_tokens': 900, 'completion_tokens': 1, 'total_tokens': 901},
        ).model_dump())

    client = AsyncOpenAI(api_key='k', base_url='https://relay.test/v1', max_retries=0,
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    model = OpenAICompatibleToolCallingModel(client, 'gpt-5.6-luna')
    tools = (ToolDefinition('read_file', 'Read one file.', {'type': 'object'}),)
    meter = RunMeter()
    with metering(meter):
        await model.generate((UserMessage('hi ' * 200),), tools)
    request = {'tools': OpenAICompatibleToolCallingModel._build_tool_payload(tools),
               'messages': OpenAICompatibleToolCallingModel._build_message_payload((UserMessage('hi ' * 200),))}
    expected = ContextBuilder.estimate_tokens(json.dumps([request['tools'], request['messages']],
                                                         ensure_ascii=False, default=str))
    assert meter.host_estimates == [expected] and meter.requested_models == ['gpt-5.6-luna']
    assert meter.snapshot()['provider']['model_mismatch'] is True


async def test_model_events_and_the_trace_view_show_the_state():
    from app.agent.hooks import HookSet, HookedModel, using_hooks
    from app.agent.trace_view import _line

    events = []

    class Recorder:
        def observe(self, event):
            events.append(event)

    class Fake:
        async def generate(self, messages, tools):
            from app.agent.run_meter import record_model_call
            record_model_call(SimpleNamespace(prompt_tokens=1500, completion_tokens=5), None, 'm', 2500, 'm')
            from app.agent.step_models import ModelTurn
            return ModelTurn('ok')

    with metering(RunMeter()), using_hooks(HookSet((Recorder(),), ())):
        await HookedModel(Fake()).generate((UserMessage('x'),), ())
    [after] = [e for e in events if e['type'] == 'after_model']
    assert (after['host_estimate'], after['provider_ratio'], after['provider_state']) == (2500, 0.6, 'dropped')
    span = {'kind': 'model', 'label': '1', 'status': 'ok', 'seconds': 1.0,
            'attrs': {k: after[k] for k in ('prompt_tokens', 'host_estimate', 'provider_ratio', 'provider_state')}}
    assert '本机估算 2,500，报告/估算 0.6（内容可能被丢弃）' in _line(span)


def test_the_command_line_warns_before_the_status_line_only_on_an_anomaly():
    from app.agent.__main__ import report
    from app.models.taskstate import TaskStatus

    def lines(provider):
        out = []
        result = SimpleNamespace(content='answer', user_message=None, status=TaskStatus.COMPLETED,
                                 execution_count=1, replan_count=0, usage={'provider': provider})
        report(result, out.append)
        return out
    plain = lines(ps.summary([7.1], ['m'], ['m']))
    assert not any('注意' in line for line in plain) and plain[-1].startswith('\nStatus:')
    warned = lines(ps.summary([0.5], ['m'], ['m']))
    assert '注意' in warned[-2] and warned[-1].startswith('\nStatus:')


def test_the_bench_records_and_groups_by_state():
    from bench.run_bench import state_summary, usage_fields
    record = {'usage': {'model_calls': 1, 'provider': ps.summary([2.36], ['a'], ['b'])}}
    fields = usage_fields(record)
    assert (fields['provider_state'], fields['provider_states'], fields['provider_ratios'],
            fields['model_mismatch']) == ('padded', ['padded'], [2.36], True)
    assert usage_fields({'usage': {'provider': {'state': 'odd', 'ratios': ['x']}}})['provider_state'] == 'unknown'
    rows = [{'task': 't1', 'mode': 'single', 'passed': True, 'provider_state': 'heavy'},
            {'task': 't2', 'mode': 'single', 'passed': False, 'provider_state': 'padded'},
            {'task': 't3', 'mode': 'single', 'passed': True}]
    table = state_summary(rows)
    assert table['heavy/single']['passed'] == 1 and table['padded/single']['passed'] == 0
    assert table['unknown/single']['tasks'] == ['t3']


# --- D-121: no false "dropped" when a relay simply added nothing; hidden tokens recorded --------------

def test_a_relay_that_added_nothing_is_plain_not_dropped():
    # hard-single-1 on 2026-12-13: 0.78 on the small first calls, then about 1.0.
    s = ps.summary([0.78, 0.78, 0.81, 0.94, 0.98, 1.0], ['m'] * 6, ['m'] * 6)
    assert (s['state'], s['states'], s['anomaly'], s['notice']) == ('plain', ['plain'], False, None)
    # Requests that really lost content (4c holdout, 0.52-0.65) are still flagged.
    s = ps.summary([0.6, 0.9], ['m'] * 2, ['m'] * 2)
    assert s['state'] == 'dropped' and s['anomaly'] and '少于本机发出的内容' in s['notice']


def test_hidden_tokens_and_their_median():
    assert ps.hidden_tokens(10493, 4400) == 6093 and ps.hidden_tokens(3512, 4486) == -974
    assert ps.hidden_tokens(None, 4486) is None and ps.hidden_tokens(3512, 0) is None
    assert ps.hidden_tokens(True, 10) is None and ps.hidden_tokens(-1, 10) is None
    s = ps.summary([2.38, 1.9, None], ['m'] * 3, ['m'] * 3, hidden=[6293, 6100, None])
    assert (s['hidden'], s['hidden_median']) == ([6293, 6100, None], 6196)
    assert ps.summary([1.0], ['m'], ['m'], hidden=[None])['hidden_median'] is None
    assert ps.summary([1.0, 1.0, 1.0], ['m'] * 3, ['m'] * 3, hidden=[5, -3, 'x'])['hidden'] == [5, -3, None]
    # Callers that pass no hidden list get empty fields, and the bands, anomaly and notice never use them.
    plain = ps.summary([1.0], ['m'], ['m'])
    assert (plain['hidden'], plain['hidden_median']) == ([], None)
    padded = ps.summary([1.0], ['m'], ['m'], hidden=[20000])
    assert (padded['state'], padded['anomaly'], padded['notice']) == ('plain', False, None)


def test_the_meter_records_hidden_tokens_per_call():
    meter = RunMeter()
    meter.record(SimpleNamespace(prompt_tokens=3512, completion_tokens=75), None, 'm', 4486, 'm')
    meter.record(SimpleNamespace(prompt_tokens=10493, completion_tokens=99), None, 'm', 4400, 'm')
    meter.record(None, 1.0, None, 3000, 'm')                                   # failed call: no usage
    provider = meter.snapshot()['provider']
    assert provider['ratios'] == [0.78, 2.38, None] and provider['states'] == ['plain', 'padded', 'unknown']
    assert (provider['hidden'], provider['hidden_median']) == ([-974, 6093, None], 2559)
    assert provider['anomaly'] is False


def test_the_trace_view_shows_the_difference_for_one_request():
    from app.agent.trace_view import _line
    attrs = {'prompt_tokens': 3512, 'host_estimate': 4486, 'provider_ratio': 0.78, 'provider_state': 'plain',
             'provider_calls': 1}
    line = _line({'kind': 'model', 'label': '1', 'status': 'ok', 'seconds': 1.0, 'attrs': attrs})
    assert '本机估算 4,486，报告/估算 0.78（与发出的相当），相差 -974' in line
    padded = _line({'kind': 'model', 'label': '1', 'status': 'ok', 'seconds': 1.0,
                    'attrs': {**attrs, 'prompt_tokens': 10493, 'host_estimate': 4400, 'provider_ratio': 2.38,
                              'provider_state': 'padded'}})
    assert '相差 +6,093' in padded
    # With retries the reported figure is a sum over requests, so no difference is shown.
    retried = _line({'kind': 'model', 'label': '1', 'status': 'ok', 'seconds': 1.0,
                     'attrs': {**attrs, 'provider_calls': 2}})
    assert '相差' not in retried and '报告/估算 0.78' in retried


def test_the_bench_row_carries_the_hidden_median():
    from bench.run_bench import usage_fields
    record = {'usage': {'model_calls': 2, 'provider': ps.summary([2.38, 1.6], ['m'] * 2, ['m'] * 2,
                                                                 hidden=[6293, 6100])}}
    assert usage_fields(record)['provider_hidden_median'] == 6196
    # Results written before D-121 have no such key.
    old = usage_fields({'usage': {'provider': {'state': 'plain', 'ratios': [1.0]}}})
    assert old['provider_hidden_median'] is None


# --- D-145: a request that shows its tools but withholds them; the provider may not count them ---------

SHOWN = tuple(ToolDefinition(f'tool_{i}', 'What this tool does, at some length. ' * 6, {'type': 'object'})
              for i in range(8))
QUESTION = (UserMessage('Continue the answer. ' * 40),)


def sizes():
    """The host's own sizes of the request: everything, and the tool definitions alone."""
    tools = OpenAICompatibleToolCallingModel._build_tool_payload(SHOWN)
    messages = OpenAICompatibleToolCallingModel._build_message_payload(QUESTION)
    return tuple(ContextBuilder.estimate_tokens(json.dumps(value, ensure_ascii=False))
                 for value in ([tools, messages], tools))


FULL, TOOLS = sizes()
MESSAGES = FULL - TOOLS


async def ask(*reported, tools=ToolsShownOnly(SHOWN), wrap=lambda model: model):
    """One request per reported prompt size (None: no usage) through the real adapter."""
    replies = list(reported)

    def respond(request):
        assert json.loads(request.content).get('tool_choice') == (
            'none' if isinstance(tools, ToolsShownOnly) else None)
        prompt = replies.pop(0)
        usage = None if prompt is None else {'prompt_tokens': prompt, 'completion_tokens': 1,
                                             'total_tokens': prompt + 1}
        return httpx.Response(200, json=ChatCompletion(
            id='t', created=0, model='m', object='chat.completion', usage=usage,
            choices=[{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': 'ok'}}],
        ).model_dump())

    client = AsyncOpenAI(api_key='k', base_url='https://relay.test/v1', max_retries=0,
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    model = wrap(OpenAICompatibleToolCallingModel(client, 'm', max_retries=0))
    meter = RunMeter()
    with metering(meter):
        for _ in reported:
            await model.generate(QUESTION, tools)
    return meter


async def test_withheld_tools_the_provider_did_not_count_are_no_dropped_content():
    assert MESSAGES / FULL < ps.DROPPED_BELOW                      # what used to give the warning
    provider = (await ask(MESSAGES)).snapshot()['provider']
    assert (provider['state'], provider['ratios'], provider['hidden']) == ('plain', [1.0], [0])
    assert provider['anomaly'] is False and provider['notice'] is None


async def test_withheld_tools_the_provider_counted_are_plain_too():
    provider = (await ask(FULL, MESSAGES + TOOLS // 2)).snapshot()['provider']
    assert (provider['states'], provider['ratios'], provider['notice']) == (['plain'], [1.0, 1.0], None)


async def test_content_dropped_from_a_request_with_withheld_tools_is_still_flagged():
    reported = int(MESSAGES * 0.6)
    provider = (await ask(reported)).snapshot()['provider']
    # Compared with the messages alone, since the tools may be missing from the report.
    assert provider['ratios'] == [round(reported / MESSAGES, 2)] and provider['state'] == 'dropped'
    assert provider['hidden'] == [reported - MESSAGES] and '少于本机发出的内容' in provider['notice']


async def test_above_the_range_nothing_changes():
    from app.services.request_fitter import calibration_for
    meter = await ask(FULL + 5000)
    provider = meter.snapshot()['provider']
    assert meter.host_estimates == [FULL] and provider['ratios'] == [round((FULL + 5000) / FULL, 2)]
    assert provider['hidden'] == [5000]
    with metering(meter):
        assert calibration_for(None) == 5000                       # the window calibration (D-122)


async def test_a_request_that_may_call_its_tools_is_compared_as_before():
    meter = await ask(MESSAGES, tools=SHOWN)
    provider = meter.snapshot()['provider']
    assert meter.host_estimates == [FULL] and provider['ratios'] == [round(MESSAGES / FULL, 2)]
    assert provider['state'] == 'dropped' and '少于本机发出的内容' in provider['notice']


async def test_withheld_tools_without_a_usage_report_are_unknown():
    meter = await ask(None)
    provider = meter.snapshot()['provider']
    assert meter.host_estimates == [FULL] and meter.latest_hidden(None) is None
    assert (provider['state'], provider['ratios'], provider['notice']) == ('unknown', [None], None)
    assert ps.comparable_estimate(None, 900, 400) == 900 and ps.comparable_estimate(500, None, 400) is None


async def test_the_trace_event_and_the_usage_agree_on_withheld_tools():
    from app.agent.hooks import HookSet, HookedModel, using_hooks
    events = []
    observer = SimpleNamespace(observe=events.append)
    with using_hooks(HookSet((observer,), ())):
        meter = await ask(MESSAGES, wrap=HookedModel)
    [after] = [e for e in events if e['type'] == 'after_model']
    provider = meter.snapshot()['provider']
    assert [after['provider_ratio']] == provider['ratios'] == [1.0]
    assert after['provider_state'] == provider['state'] == 'plain' and after['host_estimate'] == MESSAGES
