"""Format repairs follow the model's profile (D-128): off, JSON answers are kept and flagged; the
checks of whether the model answered at all (empty, hollow, echo) stay on."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.agent.agent_loop import AgentLoopRunner, LoopOptions, _context_message
from app.agent.answer_repairs import format_repairs_on
from app.agent.run_meter import RunMeter, metering
from app.agent.step_models import ModelTurn, StepOutcome, SystemMessage
from app.agent.step_runner import StepFormatError
from app.config import Settings
from app.models.model_profile import ModelProfile, load_profiles
from app.tools.current_time_tool import CurrentTimeTool
from app.tools.tool_registry import ToolRegistry
from loop_fakes import started_context


class ScriptedModel:
    def __init__(self, *turns, repairs=None):
        self._turns = list(turns)
        self.requests = []
        if repairs is not None:
            self.profile = SimpleNamespace(answer_repairs=repairs)

    async def generate(self, messages, tools=()):
        self.requests.append((tuple(messages), tools))
        return self._turns.pop(0)


async def _run(model, registry=None, goal='回答问题'):
    runner = AgentLoopRunner(model, registry or ToolRegistry(), LoopOptions())
    with metering(RunMeter()) as meter:
        out = await runner.run(started_context(goal=goal))
    return runner, out, meter.snapshot()


def test_repairs_follow_the_profile_and_stay_on_without_one():
    assert format_repairs_on(SimpleNamespace()) is True
    assert format_repairs_on(SimpleNamespace(profile=None)) is True
    assert format_repairs_on(SimpleNamespace(profile=SimpleNamespace(answer_repairs=True))) is True
    assert format_repairs_on(SimpleNamespace(profile=SimpleNamespace(answer_repairs=False))) is False


@pytest.mark.parametrize('payload', ['{"content":"好的"}', '{"answer":"x","confidence":0.9}',
                                     '```json\n{"text":"x"}\n```'])
async def test_off_a_json_answer_is_kept_as_it_is_and_flagged(payload):
    model = ScriptedModel(ModelTurn(payload), repairs=False)
    runner, out, usage = await _run(model)
    assert out.outcome is StepOutcome.SUCCEEDED and out.content == payload
    assert len(model.requests) == 1 and runner.format_repair_count == 0
    assert runner.json_answer is True
    assert usage['answer_envelope'] == {'unwrapped': 0, 'hollow': 0, 'reminded': 0, 'kept': 1}


async def test_on_the_same_answer_is_still_unwrapped():
    model = ScriptedModel(ModelTurn('{"content":"好的"}'), repairs=True)
    runner, out, _ = await _run(model)
    assert out.content == '好的' and runner.json_answer is False


async def test_off_a_plain_answer_is_untouched():
    model = ScriptedModel(ModelTurn('好的'), repairs=False)
    runner, out, usage = await _run(model)
    assert out.content == '好的' and runner.json_answer is False and 'answer_envelope' not in usage


async def test_off_the_tool_arguments_reminder_is_skipped():
    registry = ToolRegistry()
    registry.register(CurrentTimeTool())
    model = ScriptedModel(ModelTurn('{"timezone":"UTC"}'), repairs=False)
    runner, out, _ = await _run(model, registry)
    assert out.content == '{"timezone":"UTC"}' and len(model.requests) == 1 and runner.json_answer is True


async def test_off_a_hollow_answer_still_counts_as_empty():
    model = ScriptedModel(ModelTurn('{}'), ModelTurn('最终答案'), repairs=False)
    runner, out, usage = await _run(model)
    assert out.content == '最终答案' and len(model.requests) == 2
    assert model.requests[1][0][-1] == SystemMessage(
        'HOST: your reply was an empty JSON object. Reply with the final answer as plain text, not JSON.')
    assert usage['answer_envelope']['hollow'] == 1


async def test_off_an_echoed_context_still_counts_as_empty():
    context = started_context(goal='回答问题')
    echo = json.dumps(json.loads(_context_message(context)), ensure_ascii=False)
    model = ScriptedModel(ModelTurn(echo), ModelTurn(echo), ModelTurn(echo), repairs=False)
    runner = AgentLoopRunner(model, ToolRegistry(), LoopOptions())
    with pytest.raises(StepFormatError):
        with metering(RunMeter()):
            await runner.run(context)
    assert len(model.requests) == 3


def _settings(**kw):
    fields = {'dashscope_api_key': 'ds-key', 'dashscope_base_url': 'https://dashscope.test/v1',
              'agent_model_base_url': '', 'agent_model_api_key': '', 'agent_model': '', **kw}
    return Settings(_env_file=None, **fields)


def test_the_default_profile_takes_the_setting_and_is_off_by_default():
    assert _settings().agent_model_profile.answer_repairs is False
    assert _settings(agent_answer_repairs=True).agent_model_profile.answer_repairs is True
    with pytest.raises(TypeError):
        ModelProfile('x', 'https://x.test/v1', 'X_KEY', 'm', 1000, 100, 30, answer_repairs=1)


def test_a_profile_in_the_file_does_not_inherit_the_setting(tmp_path, monkeypatch):
    monkeypatch.setenv('X_KEY', 'k')
    path = tmp_path / 'models.toml'
    path.write_text('[profiles.a]\nbase_url = "https://a.test/v1"\napi_key_env = "X_KEY"\nmodel = "a"\n'
                    '[profiles.b]\nbase_url = "https://b.test/v1"\napi_key_env = "X_KEY"\nmodel = "b"\n'
                    'answer_repairs = true\n[roles]\nmain = "a"\nmember = "b"\n', encoding='utf-8')
    s = _settings(agent_answer_repairs=True)
    profiles = load_profiles(path, s.agent_model_profile, s)
    assert profiles.role('main').answer_repairs is False and profiles.role('member').answer_repairs is True


def test_show_limits_names_the_switch():
    from app.agent.run_limits import RunLimits
    rows = RunLimits.current(settings=_settings(agent_answer_repairs=True)).rows()
    assert any('AGENT_ANSWER_REPAIRS' in row[1] and row[2] == '开' for row in rows)
