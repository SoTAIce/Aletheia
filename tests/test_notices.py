"""The host's notes under an answer come from one table and travel with their texts (D-127)."""

from types import SimpleNamespace

from app.agent.__main__ import report
from app.agent.agent_loop import LOOP_STEP, AgentLoopRunner
from app.agent.loop_run import LoopRun
from app.agent.notices import NOTICES, answer_notices
from app.agent.run_meter import RunMeter, metering
from app.agent.runtime import CUT_SHORT_NOTICES, JSON_ANSWER_NOTICE, UNVERIFIED_NOTICE
from app.agent.step_models import ModelTurn
from app.models.run_state import RunMemory, RunState
from app.models.taskstate import TaskStatus
from app.tools.tool_registry import ToolRegistry

MULTI = '{"answer": "x", "confidence": 0.9}'


class Scripted:
    def __init__(self, *turns):
        self.turns = list(turns)

    async def generate(self, messages, tools=()):
        return self.turns.pop(0)


def loop_run(model):
    return LoopRun(RunMemory(RunState('user', 'answer the question')), model, ToolRegistry(),
                   runner_factory=lambda deps: AgentLoopRunner(deps.model, deps.tool_registry),
                   step_description=LOOP_STEP)


def test_the_old_names_read_the_table():
    assert UNVERIFIED_NOTICE == NOTICES['unverified_changes']
    assert JSON_ANSWER_NOTICE == NOTICES['json_answer']
    assert CUT_SHORT_NOTICES == {r: NOTICES[f'cut_short.{r}'] for r in ('rounds', 'calls', 'stall', 'refused')}


def test_display_order_and_codes():
    usage = {'json_answer': True, 'cut_short': 'stall', 'unverified_changes': True,
             'provider': {'notice': '注意：换了模型。'}}
    assert [n['code'] for n in answer_notices(usage)] == [
        'unverified_changes', 'cut_short.stall', 'json_answer', 'provider']
    assert answer_notices(usage)[-1]['text'] == '注意：换了模型。'


def test_malformed_flags_and_long_provider_notes_are_left_out():
    assert answer_notices({'json_answer': 'yes', 'cut_short': 'odd', 'unverified_changes': 1}) == []
    assert answer_notices({'provider': {'notice': 'n' * 301}}) == []
    assert answer_notices(None) == [] and answer_notices([]) == []


def test_a_provider_summary_without_its_text_is_read_the_same_way():
    summary = {'anomaly': True, 'model_mismatch': True, 'requested_names': ['a'], 'response_names': ['b']}
    [note] = answer_notices({'provider': summary})
    assert note['code'] == 'provider' and 'a' in note['text'] and 'b' in note['text']


async def test_loop_run_puts_the_notes_into_usage():
    with metering(RunMeter()):
        result = await loop_run(Scripted(ModelTurn(MULTI), ModelTurn(MULTI))).run()
    assert result.status is TaskStatus.COMPLETED
    assert result.usage['json_answer'] is True
    assert result.usage['notices'] == [{'code': 'json_answer', 'text': JSON_ANSWER_NOTICE}]


async def test_no_notes_no_key():
    with metering(RunMeter()):
        result = await loop_run(Scripted(ModelTurn('answer'))).run()
    assert 'notices' not in result.usage


def test_the_command_line_prints_the_texts_in_order():
    lines = []
    usage = {'unverified_changes': True, 'json_answer': True, 'provider': {'notice': '注意：换了模型。'}}
    report(SimpleNamespace(content='answer', user_message=None, status=TaskStatus.COMPLETED, execution_count=1,
                           replan_count=0, usage=usage), lines.append)
    shown = [line for line in lines if line.startswith('\n注意')]
    assert shown == [f'\n{UNVERIFIED_NOTICE}', f'\n{JSON_ANSWER_NOTICE}', '\n注意：换了模型。']
