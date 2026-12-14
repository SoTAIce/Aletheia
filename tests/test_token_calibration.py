"""D-122: the request fitter adds what the provider counted beyond our estimate on the latest call of
the same model profile (never below zero), so compaction and fitting see hidden relay additions.
docs/token_calibration_plan.md. No model is called."""

import json
import math
from types import SimpleNamespace

import pytest

from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import AssistantMessage, ModelTurn, SystemMessage, ToolCall, ToolMessage, UserMessage
from app.agent.tool_calling_model import ModelContextOverflowError
from app.services.context_manager import ContextBudgetError, ContextManager
from app.services.request_fitter import calibration_for, current_calibration


def profile(name):
    return SimpleNamespace(name=name, estimated_cost=lambda prompt, completion: None, accepted_models=())


def meter_with(*calls):
    """calls: (reported prompt tokens, host estimate, profile name or None)."""
    meter = RunMeter()
    for reported, estimate, name in calls:
        meter.record(SimpleNamespace(prompt_tokens=reported, completion_tokens=1), None, 'm', estimate, 'm',
                     profile=profile(name) if name else None)
    return meter


class Fake:
    """A model that records what it was sent and the calibration in force."""

    def __init__(self, name=None, fail_first=False):
        self.profile = profile(name) if name else None
        self.fail_first = fail_first
        self.seen = []

    async def generate(self, messages, tools):
        self.seen.append((tuple(messages), current_calibration()))
        if self.fail_first and len(self.seen) == 1:
            raise ModelContextOverflowError('too long')
        return ModelTurn('ok')


def manager(window):
    return ContextManager(window_tokens=window, output_tokens=20, safety_tokens=10, token_counter=len)


# ------------------------------------------------------------------ the calibration itself
def test_no_meter_or_no_earlier_call_means_no_calibration():
    assert calibration_for(Fake()) == 0
    with metering(RunMeter()):
        assert calibration_for(Fake()) == 0
    with metering(meter_with((None, 4400, None))):           # failed call: no reported figure
        assert calibration_for(Fake()) == 0


def test_only_upwards():
    with metering(meter_with((10493, 4400, None))):
        assert calibration_for(Fake()) == 6093
    with metering(meter_with((3512, 4486, None))):            # the estimate ran high: no change
        assert calibration_for(Fake()) == 0


def test_the_latest_call_of_the_same_profile():
    meter = meter_with((10000, 4000, 'main'), (5000, 5000, 'member'), (9000, 8000, 'main'), (2000, 2000, None))
    with metering(meter):
        assert calibration_for(Fake('main')) == 1000
        assert calibration_for(Fake('member')) == 0
        assert calibration_for(Fake()) == 0                      # no profile name: only unnamed calls
        assert calibration_for(Fake('other')) == 0
    assert meter.latest_hidden('main') == 1000 and meter.latest_hidden('other') is None


def test_calibration_lives_only_during_one_call():
    async def run():
        fake = Fake()
        with metering(meter_with((10493, 4400, None))):
            await manager(100000).generate(fake, (UserMessage('hi'),), ())
        return fake
    import asyncio
    fake = asyncio.run(run())
    assert fake.seen[0][1] == 6093
    assert current_calibration() == 0


# ------------------------------------------------------------------ the three size checks
def test_count_request_outside_a_call_is_unchanged():
    messages = (SystemMessage('system'), UserMessage('goal'))
    with metering(meter_with((10493, 4400, None))):
        assert manager(100000).count_request(messages, ()) == len(json.dumps(
            {'messages': [{'role': 'system', 'content': 'system'}, {'role': 'user', 'content': 'goal'}],
             'tools': []}, ensure_ascii=False)) + 30


def _history(outputs=8, chars=2000):
    messages = [SystemMessage('system'), UserMessage('goal')]
    for i in range(outputs):
        call = ToolCall(f'c{i}', 'read_file', {'path': f'f{i}.py'})
        messages.append(AssistantMessage(None, (call,)))
        messages.append(ToolMessage(f'c{i}', json.dumps({'content': 'x' * chars})))
    return tuple(messages)


async def test_a_hidden_addition_brings_the_light_tier_forward():
    messages = _history()
    size = manager(10**7).count_request(messages, ())
    window = math.ceil(size / 0.6) + 10                          # just under 60% without calibration
    plain, padded = Fake(), Fake()
    await manager(window).generate(plain, messages, (), compact=True)
    with metering(meter_with((10493, 4400, None))):
        await manager(window).generate(padded, messages, (), compact=True)
    assert plain.seen[0][0] == messages                          # nothing shortened
    sent = padded.seen[0][0]
    assert sent != messages and 'older output shortened' in sent[3].content
    assert padded.seen[0][1] == 6093


async def test_fitting_happens_before_the_provider_refuses():
    messages = (SystemMessage('system'), UserMessage('goal'))
    exact = manager(10**7).count_request(messages, ())
    fake = Fake()
    await manager(exact).generate(fake, messages, ())            # fits exactly without calibration
    with metering(meter_with((5000, 4000, None))):
        with pytest.raises(ContextBudgetError):
            await manager(exact).generate(Fake(), messages, ())  # +1000 no longer fits: no call is made
    assert len(fake.seen) == 1


async def test_the_overflow_retry_is_unchanged():
    fake = Fake(fail_first=True)
    with metering(meter_with((10493, 4400, None))):
        turn = await manager(10**7).generate(fake, (UserMessage('hi'),), ())
    assert turn.content == 'ok' and len(fake.seen) == 2
    assert [calibration for _, calibration in fake.seen] == [6093, 6093]


# ------------------------------------------------------------------ the event and the trace
async def test_the_before_model_event_carries_the_calibration_only_when_nonzero():
    from app.agent.hooks import HookSet, HookedModel, using_hooks

    events = []

    class Recorder:
        def observe(self, event):
            events.append(event)

    with using_hooks(HookSet((Recorder(),), ())):
        with metering(meter_with((10493, 4400, None))):
            await manager(10**7).generate(HookedModel(Fake()), (UserMessage('hi'),), ())
        with metering(meter_with((3512, 4486, None))):
            await manager(10**7).generate(HookedModel(Fake()), (UserMessage('hi'),), ())
    before = [e for e in events if e['type'] == 'before_model']
    assert before[0]['calibration'] == 6093 and 'calibration' not in before[1]


def test_the_trace_view_shows_the_calibration():
    from app.agent.trace_view import _line
    line = _line({'kind': 'model', 'label': '1', 'status': 'ok', 'seconds': 1.0,
                  'attrs': {'prompt_tokens': 10493, 'calibration': 6093}})
    assert '装窗校准 +6,093' in line
    assert '装窗校准' not in _line({'kind': 'model', 'label': '1', 'status': 'ok', 'seconds': 1.0,
                                    'attrs': {'prompt_tokens': 10493}})


# ------------------------------------------------------------------ replay of 2026-12-13 (plan 6.1)
# (reported, estimate) of every single-request call, copied from the audit records of the runs.
SINGLE_1 = [(10493, 4411), (12823, 6545), (12977, 6708), (13509, 7254), (13695, 7456), (14059, 7838),
            (14952, 8772), (15932, 9633), (16293, 9993), (16425, 10132)]


def test_replay_keeps_the_underestimate_small():
    meter = RunMeter()
    worst = 0
    for reported, estimate in SINGLE_1:
        with metering(meter):
            calibrated = estimate + calibration_for(Fake())
        if meter.call_log:
            worst = max(worst, reported - calibrated)
        meter.record(SimpleNamespace(prompt_tokens=reported, completion_tokens=1), None, 'm', estimate, 'm')
    assert worst <= 1000
    assert max(reported - estimate for reported, estimate in SINGLE_1) > 6000
